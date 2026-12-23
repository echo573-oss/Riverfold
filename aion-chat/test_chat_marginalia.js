'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const ROOT = __dirname;
const marginalia = require('./static/chat-marginalia.js');

function functionBlock(source, startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  const end = source.indexOf(endMarker, start);
  assert.notEqual(start, -1, `missing ${startMarker}`);
  assert.notEqual(end, -1, `missing ${endMarker}`);
  return source.slice(start, end);
}

function loadPrivateRenderer() {
  const source = fs.readFileSync(path.join(ROOT, 'static', 'chat.js'), 'utf8');
  const markdown = require('./static/chatroom-markdown.js');
  const rendererSource = functionBlock(
    source,
    'const PRIVATE_MESSAGE_SPECIAL_TOKEN_RE',
    'function renderMessages',
  );
  const context = {
    document: { readyState: 'loading', addEventListener() {} },
    _memoryRecordMsgIds: new Set(),
    escHtml: markdown.escapeHtml,
    fmtTime: () => '16:42',
    formatMsg: markdown.escapeHtml,
    renderAttachments: () => '',
    renderBandVibrationNote: () => '',
    stripWishFulfillmentMarker: value => value,
    withWishFallbackAttachments: message => message.attachments || [],
    worldBook: { user_name: '知', ai_name: '岚' },
    window: {
      ChatroomMarkdown: markdown,
      SystemNoticeUI: require('./static/system-notice-ui.js'),
      ChatMarginalia: marginalia,
    },
  };
  context.window.AionPat = require('./static/pat.js');
  context.window.addEventListener = () => {};
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(path.join(ROOT, 'static', 'kitchen-cards.js'), 'utf8'), context);
  vm.runInContext(`${rendererSource}\nthis.renderPrivateMessage = renderPrivateMessageHTML;`, context);
  return context.renderPrivateMessage;
}

function loadChatroomRenderer() {
  const source = fs.readFileSync(path.join(ROOT, 'static', 'chatroom.js'), 'utf8');
  const markdown = require('./static/chatroom-markdown.js');
  const rendererSource = [
    functionBlock(source, 'function crMsgMenuHtml', 'function crCanRateAiMsg'),
    functionBlock(source, 'function crMsgSenderLineHtml', 'function crEnsureMsgMenu'),
    functionBlock(source, 'function crBubbleParts', 'let crProactiveCompanionshipStatus'),
    functionBlock(source, 'function crBubbleUnitHtml', 'function crBandVibrationNoteHtml'),
    functionBlock(source, 'function crPrivateWhisperNoteHtml', 'let crMsgFeedbackPopover'),
  ].join('\n');
  const context = {
    // 消息菜单按当前房间决定入口；渲染单条消息时没有打开的房间（夹具跟上页面状态）。
    currentRoom: null,
    document: { readyState: 'loading', addEventListener() {} },
    AVATARS: { user: '/u.png', aion: '/a.png', connor: '/c.png' },
    crMemoryRecordMsgIds: new Set(),
    crName: sender => ({ user: '知', aion: '岚', connor: 'Lumi' })[sender],
    crStripWishFulfillmentMarker: value => value,
    crWithWishFallbackAttachments: message => message.attachments || [],
    crBandVibrationNoteHtml: () => '',
    crMsgFeedbackHtml: () => '',
    esc: markdown.escapeHtml,
    escWithTransfer: markdown.escapeHtml,
    escWithImages: markdown.escapeHtml,
    renderToyAttachments: () => '',
    renderAttachments: () => '',
    timeStr: () => '16:42',
    window: {
      LoungeVisitUI: null,
      ChatroomMarkdown: markdown,
      SystemNoticeUI: require('./static/system-notice-ui.js'),
      ChatMarginalia: marginalia,
    },
  };
  context.window.AionPat = require('./static/pat.js');
  context.window.addEventListener = () => {};
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(path.join(ROOT, 'static', 'kitchen-cards.js'), 'utf8'), context);
  vm.runInContext(`${rendererSource}\nthis.renderMessage = msgHTML;`, context);
  return context.renderMessage;
}

test('extract keeps only the first non-empty marginalia and preserves paragraphs', () => {
  const sample = [
    '会。但不是每句话都有。',
    '[边注：第一反应是立刻说“当然会”，但还是把频率说清楚。]',
    '',
    '也不是脑子里同时躺着三份完整答案等你挑。',
    '【边注: 第二条多余边注应只隐藏不覆盖第一条】',
  ].join('\n');
  const parsed = marginalia.extract(sample);
  assert.equal(parsed.note, '第一反应是立刻说“当然会”，但还是把频率说清楚。');
  assert.equal(parsed.text, '会。但不是每句话都有。\n\n也不是脑子里同时躺着三份完整答案等你挑。');
});

test('extract ignores empty marginalia, mixed brackets, and user syntax discussion', () => {
  const empty = marginalia.extract('正文还在。【 边注 ：   ]');
  assert.equal(empty.text, '正文还在。');
  assert.equal(empty.note, '');

  const multiline = marginalia.extract('正文第一句。\n[边注：原本想用更重的词\n后来收住了一点。】');
  assert.equal(multiline.text, '正文第一句。');
  assert.equal(multiline.note, '原本想用更重的词\n后来收住了一点。');

  const userMsg = marginalia.extract('用法就是 [边注：内容]', { isUser: true });
  assert.equal(userMsg.text, '用法就是 [边注：内容]');
  assert.equal(userMsg.note, '');
});

test('stripStreaming hides complete and incomplete marginalia without hurting normal brackets', () => {
  assert.equal(marginalia.stripStreaming('先这样回。[边注：还没写完的岔路'), '先这样回。');
  assert.equal(marginalia.stripStreaming('先这样回。\n[边注'), '先这样回。');
  assert.equal(marginalia.stripStreaming('普通文本 [参考] 还在'), '普通文本 [参考] 还在');
});

test('toggle switches collapsed and expanded states symmetrically', () => {
  const attrs = { 'data-marginalia-state': 'collapsed' };
  const btnAttrs = { 'aria-expanded': 'false', 'aria-label': '展开边注', title: '查看边注' };
  const panel = {
    hidden: true,
    classList: { contains: cls => cls === 'msg-marginalia-panel' },
  };
  const stage = {
    children: [panel],
    getAttribute: k => attrs[k],
    setAttribute: (k, v) => { attrs[k] = v; },
  };
  const button = {
    closest: sel => (sel === '.msg-marginalia-stage' ? stage : null),
    setAttribute: (k, v) => { btnAttrs[k] = v; },
  };

  assert.equal(marginalia.toggle(button), true);
  assert.equal(attrs['data-marginalia-state'], 'expanded');
  assert.equal(btnAttrs['aria-expanded'], 'true');
  assert.equal(btnAttrs['aria-label'], '收起边注');
  assert.equal(panel.hidden, false);

  assert.equal(marginalia.toggle(button), false);
  assert.equal(attrs['data-marginalia-state'], 'collapsed');
  assert.equal(btnAttrs['aria-expanded'], 'false');
  assert.equal(btnAttrs['aria-label'], '展开边注');
  assert.equal(panel.hidden, true);
});

test('private chat hides raw protocol, renders fold toggle, and separates monologue from marginalia', () => {
  const render = loadPrivateRenderer();
  const html = render({
    id: 'p1',
    role: 'assistant',
    created_at: 1,
    attachments: [],
    content: '[心里嘀咕：其实有点想笑。]\n会。但不是每句话都有。\n[边注：第一反应想说当然会，但那样会夸大频率。]',
  });
  assert.doesNotMatch(html, /\[边注/);
  assert.match(html, /class="inner-monologue-line"/);
  assert.match(html, /其实有点想笑。/);
  assert.match(html, /class="msg-marginalia-stage" data-marginalia-state="collapsed"/);
  assert.match(html, /class="msg-marginalia-toggle"/);
  assert.match(html, /class="msg-marginalia-panel"[^>]*hidden/);
  assert.match(html, /第一反应想说当然会，但那样会夸大频率。/);

  const userHtml = render({
    id: 'u1',
    role: 'user',
    created_at: 2,
    attachments: [],
    content: '协议格式是 [边注：内容]',
  });
  assert.doesNotMatch(userHtml, /msg-marginalia-stage/);
  assert.match(userHtml, /\[边注：内容\]/);
});

test('chatroom renders marginalia anchored to sender without extra signature and hides raw text', () => {
  const render = loadChatroomRenderer();
  for (const sender of ['aion', 'connor']) {
    const html = render({
      id: `cr-${sender}`,
      sender,
      created_at: 1,
      attachments: [],
      content: '[心里嘀咕：先接住这句。]\n会。但不是每句话都有。\n[边注：原本想展开讲三点，最后收住了。]',
    });
    assert.doesNotMatch(html, /\[边注/);
    assert.match(html, /class="inner-monologue-line"/);
    assert.match(html, /class="msg-marginalia-stage" data-marginalia-state="collapsed"/);
    assert.match(html, /原本想展开讲三点，最后收住了。/);
    assert.doesNotMatch(html, /msg-marginalia-panel[\s\S]*?(岚|Lumi)/);
  }
});

test('wallpaper strips marginalia while preserving dialogue and monologue', () => {
  const wallpaperScript = fs.readFileSync(path.join(ROOT, 'static', 'wallpaper.html'), 'utf8');
  const wallpaperSource = wallpaperScript.slice(
    wallpaperScript.indexOf('const WALLPAPER_STRUCTURED_LINE_RE'),
    wallpaperScript.indexOf('function _addOneBubble('),
  );
  const wallpaperContext = {};
  vm.runInNewContext(wallpaperSource, wallpaperContext);
  const items = JSON.parse(JSON.stringify(wallpaperContext.wallpaperMessageItems(
    '[心里嘀咕：悄悄记着。]\n正文还在。\n[边注：换掉了一句更重的说法。]',
  )));
  assert.deepStrictEqual(items, [
    { type: 'monologue', text: '悄悄记着。' },
    { type: 'bubble', text: '正文还在。' },
  ]);
});
