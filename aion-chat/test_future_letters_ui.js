'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const ui = require('./static/future-letters.js');

test('renderEnvelopeCardHtml hides body, renders visual traits, and escapes XSS', () => {
  const html = ui.renderEnvelopeCardHtml({
    id: 'flt_demo1',
    author_id: 'aion',
    author_name: '岚',
    recipient_id: 'user',
    recipient_name: '知',
    title: '写给<script>alert(1)</script>以后',
    epigraph: '雨天再拆',
    body: 'SHOULD_NEVER_RENDER_ON_ENVELOPE',
    visual_style: {
      envelope_color: 'sage-mist',
      wax_seal: 'pine-wax',
      postmark: '冬夜窗边',
    },
    written_at: '2026-12-15T10:00:00Z',
    unlock_hint: '随机来信（2027-01-01 至 2027-06-01 之间某天到来）',
    writing_mode: 'quiet_solitude',
    is_opened: false,
    can_open: false,
    requires_condition_confirm: false,
    integrity_ok: true,
  });

  assert.ok(!html.includes('SHOULD_NEVER_RENDER_ON_ENVELOPE'));
  assert.ok(!html.includes('<script>'));
  assert.ok(html.includes('&lt;script&gt;'));
  assert.match(html, /data-motif="[0-5]"/);
  assert.ok(!html.includes('open-or-read'));
  assert.ok(html.includes('冬夜窗边'));
  assert.equal(ui.envelopeActionLabel({state:'sealed', unlock_mode:'scheduled'}), '未到期');
  assert.equal(ui.envelopeActionLabel({state:'sealed', unlock_mode:'random'}), '待到来');
});

test('按分类匹配六种装饰，开放分类按 ID 稳定分配', () => {
  const render = (category_label, is_opened) => ui.renderEnvelopeCardHtml({id:'abc', category_label, is_opened});
  ['想念','成长','惊喜','日常','秘密','约定'].forEach((label, i) => {
    const opened = render(label, true);
    assert.ok(opened.includes('is-opened'));
    for (const html of [opened, render(label, false)]) {
      assert.ok(html.includes(`data-motif="${i}"`));
      assert.equal(html.split(label).length, 2);
    }
  });
  const motif = label => render(label, false).match(/data-motif="(\d)"/)[1];
  assert.equal(motif('纸飞机'), motif('小石头'));
});

test('envelopeActionLabel distinguishes opened, condition, ready, and sealed states', () => {
  assert.equal(ui.envelopeActionLabel({ is_opened: true, can_open: true }), '重读');
  assert.equal(ui.envelopeActionLabel({ is_opened: false, can_open: false }), '仅收信人可拆');
  assert.equal(
    ui.envelopeActionLabel({ is_opened: false, can_open: true, requires_condition_confirm: true }),
    '拆信'
  );
  assert.equal(
    ui.envelopeActionLabel({ is_opened: false, can_open: true, requires_condition_confirm: false }),
    '拆信'
  );
});

test('future-letters frontend avoids native dialogs and is registered in home-apps.js', () => {
  const jsSource = fs.readFileSync(path.join(__dirname, 'static', 'future-letters.js'), 'utf8');
  const htmlSource = fs.readFileSync(path.join(__dirname, 'static', 'future-letters.html'), 'utf8');
  const homeAppsSource = fs.readFileSync(path.join(__dirname, 'static', 'home-apps.js'), 'utf8');

  assert.ok(!/\b(?:alert|confirm|prompt)\s*\(/.test(jsSource), '不得使用浏览器原生弹窗');
  const css = fs.readFileSync(path.join(__dirname, 'static', 'future-letters.css'), 'utf8');
  assert.doesNotMatch(css, /data-paper="grid-journal"/);
  assert.match(css, /\.fl-lightbox-dialog\s*\{[^}]*margin:\s*auto/);
  assert.ok(htmlSource.includes('/static/aion-dialog.js'), '应复用统一模态弹窗');
  assert.ok(homeAppsSource.includes("id: 'future-letters'"), '应在首页与手账目录注册入口');
  assert.ok(homeAppsSource.includes("url: '/future-letters'"));
  assert.ok(jsSource.includes("model_verification === 'verified'"), '应区分显示已确认与未回报的模型状态');
  assert.ok(jsSource.includes("searchParams") || jsSource.includes("URLSearchParams"), '应支持通过 tab 参数直达写信日面板');
});

test('persona-lab branch modal exposes future_letter target without auto-triggering model', () => {
  const plabSource = fs.readFileSync(path.join(__dirname, 'static', 'persona-lab.js'), 'utf8');
  assert.ok(plabSource.includes('/api/chat-branch/targets'), '分支弹窗应动态查询已注册目标');
  assert.ok(plabSource.includes('future_letter'), '分支弹窗应支持分支到寄往以后');
  assert.ok(plabSource.includes("if (targetType === 'future_letter')"), '分支到寄往以后后不应自动触发模型回复');
});

test('renderEnvelopeCardHtml displays custom category_label and falls back to unlock_mode label', () => {
  const customHtml = ui.renderEnvelopeCardHtml({
    id: 'flt_cat_1',
    author_id: 'aion',
    author_name: '岚',
    recipient_id: 'user',
    recipient_name: '知',
    title: '给累了的你',
    unlock_mode: 'condition',
    category_label: '拥抱信',
    display_category: '拥抱信',
    writing_mode: 'present_note',
    is_opened: false,
    can_open: true,
    requires_condition_confirm: true,
    integrity_ok: true,
  });
  assert.ok(customHtml.includes('拥抱信'));

  const fallbackHtml = ui.renderEnvelopeCardHtml({
    id: 'flt_cat_2',
    author_id: 'aion',
    author_name: '岚',
    recipient_id: 'user',
    recipient_name: '知',
    title: '明年今日',
    unlock_mode: 'scheduled',
    category_label: '',
    writing_mode: 'quiet_solitude',
    is_opened: false,
    can_open: false,
    requires_condition_confirm: false,
    integrity_ok: true,
  });
  assert.ok(fallbackHtml.includes('定时信'));
});

test('SystemNoticeUI renders clickable centered future_letter_sealed notice', () => {
  const noticeUI = require('./static/system-notice-ui.js');
  const msg = {
    role: 'system',
    content: '✉️ 岚给你寄了一封拥抱信',
    attachments: [{ type: 'future_letter_sealed', letter_id: 'flt_1', href: '/future-letters' }],
  };
  assert.equal(noticeUI.isFutureLetterNotice(msg), true);
  const html = noticeUI.renderSystemNoticeContent(msg.content, { attachments: msg.attachments });
  assert.ok(html.includes('future-letter-sealed-link'));
  assert.ok(html.includes('href="/future-letters"'));
  assert.ok(html.includes('✉️ 岚给你寄了一封拥抱信'));
  assert.ok(html.includes('SystemNoticeUI.openFutureLetters(event)'));
});

test('chat and chatroom plus-menu expose write-letter prompt button', () => {
  const noticeUI = require('./static/system-notice-ui.js');
  const chatHtml = fs.readFileSync(path.join(__dirname, 'static', 'chat.html'), 'utf8');
  const chatroomHtml = fs.readFileSync(path.join(__dirname, 'static', 'chatroom.html'), 'utf8');

  assert.ok(noticeUI.FUTURE_LETTER_CHAT_PROMPT.includes('[FUTURE_LETTER_REQUEST:'));
  assert.ok(chatHtml.includes('insertFutureLetterPrompt()'));
  assert.ok(chatroomHtml.includes('crInsertFutureLetterPrompt()'));
});

test('reader audio helpers render dual-track buttons, loading state, and audio players without exposing scripts', () => {
  const aiLetter = {
    id: 'flt_audio_1',
    author_id: 'aion',
    author_name: '岚',
    audio: {
      body: { ready: false, url: null },
      voice_note: { has_script: true, ready: false, url: null },
    },
  };
  assert.equal(ui.canSynthesizeLetterAudio(aiLetter), true);
  assert.equal(ui.canSynthesizeLetterAudio({ author_id: 'user' }), false);

  const bodyIdle = ui.renderBodyAudioHtml(aiLetter, { loading: false });
  assert.ok(bodyIdle.includes('>读信</span>'));
  assert.ok(bodyIdle.includes('data-audio-generate="body"'));

  const bodyLoading = ui.renderBodyAudioHtml(aiLetter, { loading: true });
  assert.ok(bodyLoading.includes('生成中…'));
  assert.ok(bodyLoading.includes('disabled'));

  const bodyReady = ui.renderBodyAudioHtml({
    ...aiLetter,
    audio: { body: { ready: true, url: '/api/future-letters/letters/flt_audio_1/audio/body?viewer_id=user' } },
  });
  assert.ok(bodyReady.includes('<audio'));
  assert.ok(bodyReady.includes('controls'));
  assert.ok(bodyReady.includes('aria-label="播放读信"'));
  assert.ok(bodyReady.includes('type="range"'));
  assert.ok(bodyReady.includes('preload="none"'));
  assert.ok(!bodyReady.includes('data-audio-generate'));

  const noteIdle = ui.renderVoiceNoteCardHtml(aiLetter, { loading: false });
  assert.ok(noteIdle.includes('>留言</span>'));
  assert.ok(noteIdle.includes('data-audio-generate="voice_note"'));

  const noteReady = ui.renderVoiceNoteCardHtml({
    ...aiLetter,
    audio: {
      voice_note: {
        has_script: true,
        ready: true,
        url: '/api/future-letters/letters/flt_audio_1/audio/voice_note?viewer_id=user',
      },
    },
  });
  assert.ok(noteReady.includes('<audio'));
  assert.ok(noteReady.includes('data-audio-kind="voice_note"'));

  const noNote = ui.renderVoiceNoteCardHtml({
    ...aiLetter,
    audio: { voice_note: { has_script: false, ready: false, url: null } },
  });
  assert.equal(noNote, '');
});


test('renderLetterContentParts embeds inline illustrations, groups end gifts, and uses img instead of inline svg', () => {
  const letter = {
    id: 'flt_svg_ui_1',
    body: '第一段文字。\n\n[[图:botanical_1]]\n\n中间还有一段。\n\n[[图:missing_key]]\n\n结尾一段。',
    attachments: [
      {
        id: 'fla_1',
        filename: 'botanical_1.svg',
        mime_type: 'image/svg+xml',
        kind: 'illustration',
        slot_key: 'botanical_1',
        title: '银杏标本',
        caption: '秋日午后拾得',
        placement: 'inline',
      },
      {
        id: 'fla_2',
        filename: 'bookmark.svg',
        mime_type: 'image/svg+xml',
        kind: 'illustration',
        slot_key: 'bookmark_end',
        title: '复古书签',
        caption: '夹在书页里',
        placement: 'end',
      },
    ],
  };

  const parts = ui.renderLetterContentParts(letter, { viewerId: 'user' });
  assert.equal(parts.visualCount, 2);
  assert.equal(parts.inlineCount, 1);
  assert.equal(parts.endCount, 1);
  // 正文内嵌第一幅插画，且通过安全 <img> 渲染，不内联 <svg> DOM
  assert.ok(parts.bodyHtml.includes('fl-illus-card is-inline'));
  assert.ok(parts.bodyHtml.includes('<img class="fl-illus-img"'));
  assert.ok(!parts.bodyHtml.includes('<svg'));
  assert.ok(parts.bodyHtml.includes('银杏标本'));
  // 缺失占位符静默忽略，不露出原始标记
  assert.ok(!parts.bodyHtml.includes('missing_key'));
  // 信末独立陈列复古书签
  assert.ok(parts.endIllustrationsHtml.includes('复古书签'));
  assert.ok(parts.endIllustrationsHtml.includes('fla_2'));
  assert.equal(parts.otherAttachmentsHtml, '');

  // 复制正文清理占位符
  const cleaned = ui.stripMediaPlaceholders(letter.body);
  assert.ok(!cleaned.includes('[[图:'));
  assert.ok(cleaned.includes('第一段文字。'));
  assert.ok(cleaned.includes('结尾一段。'));
});

test('信箱美术包可独立加载，运行资源不引用原稿或外部路径', () => {
  const dir = path.join(__dirname, 'static', 'future-art');
  const css = fs.readFileSync(path.join(dir, 'theme.css'), 'utf8');
  const files = [...css.matchAll(/url\("([^"]+)"\)/g)].map(m => m[1]);
  assert.equal(files.length, 7);
  assert.match(css, /\.mail-continuous::after[^}]*grain\.webp[^}]*496px 496px repeat/);
  assert.match(css, /\.mail-paper\.mail-continuous[^}]*border-image-slice: 150 24 32;/);
  for (const file of files) {
    assert.match(file, /^(?:\.\/)?runtime\/[\w-]+\.(?:webp|woff2)$/);
    assert.ok(fs.statSync(path.join(dir, file)).size > 0);
  }
  const selectMotif = require('./static/future-art/motifs.js');
  assert.equal(selectMotif('勿忘我', 'demo'), 3);
  assert.match(ui.renderEnvelopeCardHtml({ id: 'demo', is_opened: true }), /mail-wax mail-broken/);
  assert.doesNotMatch(ui.renderEnvelopeCardHtml({ id: 'demo' }), /mail-broken/);
});

test('写给 AI 的信把转发操作放在火漆上，不新增底部按钮，且未到期保持静态', () => {
  const readySelf = {
    id: 'flt_self_1',
    author_id: 'aion',
    author_name: '岚',
    recipient_id: 'aion',
    recipient_name: '岚',
    title: '写给未来的自己',
    unlock_mode: 'free',
    is_available: true,
    is_opened: false,
    can_open: false,
    state: 'ready',
  };
  assert.equal(ui.canForwardToChat(readySelf), true);
  assert.equal(ui.envelopeActionLabel(readySelf), '点火漆转发');
  const readyHtml = ui.renderEnvelopeCardHtml(readySelf);
  assert.match(readyHtml, /<button[^>]*class="fl-wax-badge fl-wax-forward mail-wax"[^>]*data-action="forward-to-chat"/);
  assert.ok(!readyHtml.includes('fl-env-btn'), '不得在右下角额外增加按钮');
  assert.ok(readyHtml.includes('点火漆转发'));

  const openedSelf = { ...readySelf, is_opened: true, state: 'opened' };
  assert.equal(ui.envelopeActionLabel(openedSelf), '点火漆再转');
  const openedHtml = ui.renderEnvelopeCardHtml(openedSelf);
  assert.match(openedHtml, /fl-wax-forward mail-wax mail-broken/);
  assert.ok(!openedHtml.includes('data-action="open-or-read"'), '收信人不是用户时不得出现重读按钮');

  const sealedSelf = { ...readySelf, unlock_mode: 'scheduled', is_available: false, state: 'sealed' };
  assert.equal(ui.canForwardToChat(sealedSelf), false);
  const sealedHtml = ui.renderEnvelopeCardHtml(sealedSelf);
  assert.ok(!sealedHtml.includes('forward-to-chat'));
  assert.match(sealedHtml, /<span class="fl-wax-badge mail-wax" aria-hidden="true"><\/span>/);
  assert.ok(sealedHtml.includes('未到期'));
});

test('SystemNoticeUI renders future_letter_card compact card safely without exposing body', () => {
  const noticeUI = require('./static/system-notice-ui.js');
  const msg = {
    role: 'system',
    content: '✉️ 转发了一封岚写给自己的定时信《明年今日》',
    attachments: [{
      type: 'future_letter_card',
      letter_id: 'flt_card_1',
      author_id: 'aion',
      author_name: '岚',
      recipient_id: 'aion',
      recipient_name: '岚',
      title: '<img src=x onerror=1>明年今日',
      epigraph: '记得慢一点读',
      display_category: '定时信',
      written_at: '2026-12-23T00:00:00Z',
      wax_seal: 'pine-wax',
      body: 'NEVER_SHOW_BODY',
      href: '/future-letters',
    }],
  };
  assert.equal(noticeUI.isFutureLetterCard(msg), true);
  assert.equal(noticeUI.isFutureLetterNotice(msg), false);
  const html = noticeUI.renderSystemNoticeContent(msg.content, { attachments: msg.attachments });
  assert.ok(html.includes('future-letter-chat-card'));
  assert.ok(html.includes('岚 写给自己'));
  assert.ok(html.includes('记得慢一点读'));
  assert.ok(html.includes('data-wax-seal="pine-wax"'));
  assert.ok(html.includes('&lt;img src=x onerror=1&gt;明年今日'));
  assert.ok(!html.includes('<img '));
  assert.ok(!html.includes('NEVER_SHOW_BODY'));
});
