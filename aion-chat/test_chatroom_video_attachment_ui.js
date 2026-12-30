'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = __dirname;
const html = fs.readFileSync(path.join(root, 'static', 'chatroom.html'), 'utf8');
const script = fs.readFileSync(path.join(root, 'static', 'chatroom.js'), 'utf8');

test('chatroom file picker accepts images and videos', () => {
  const input = html.match(/<input[^>]*id="fileInput"[^>]*>/);
  assert.ok(input, 'chatroom.html 里要有附件选择框');
  const accept = (input[0].match(/accept="([^"]*)"/) || [])[1] || '';
  const types = accept.split(',').map(item => item.trim());
  // 只要求图片和视频都在可选范围里，不限定顺序或其他附件类型。
  assert.ok(types.includes('image/*'), accept);
  assert.ok(types.includes('video/*'), accept);
  assert.match(html, />上传附件</);
});

test('sent video attachments render as playable video, not image', () => {
  const renderAttachmentsSource = script.slice(
    script.indexOf('function renderAttachments('),
    script.indexOf('async function handleChatroomFileSelect('),
  );
  const attachmentContext = {
    esc: value => String(value),
    imageInteractionAttrs: () => '',
    window: {},
  };
  vm.runInNewContext(renderAttachmentsSource, attachmentContext);
  const messageHtml = attachmentContext.renderAttachments(['/cr-uploads/2026-08-22/latest.mp4']);
  assert.match(messageHtml, /<video[^>]+controls/);
  assert.doesNotMatch(messageHtml, /<img/);
});

test('pending video attachment preview renders as video', () => {
  const renderPreviewSource = script.slice(
    script.indexOf('function renderPreview('),
    script.indexOf('function removeChatroomAttachment('),
  );
  const area = { className: '', innerHTML: '' };
  const previewContext = {
    esc: value => String(value),
    pendingAttachments: [{ url: '/cr-uploads/2026-08-22/latest.mp4', type: 'video/mp4' }],
    document: { getElementById: () => area },
    window: {}, // 文档附件模块未加载时，视频仍按媒体预览

  };
  vm.runInNewContext(`${renderPreviewSource}\nrenderPreview();`, previewContext);
  assert.match(area.innerHTML, /<video/);
  assert.doesNotMatch(area.innerHTML, /<img/);
});
