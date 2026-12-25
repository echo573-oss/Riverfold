'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const STATIC = path.join(__dirname, 'static');
const ANDROID_COMMON = path.resolve(__dirname, '..', 'AionApp', 'app', 'src', 'main', 'assets', 'static', 'common.css');

test('common.css 提供弹窗分层响应式变量且与 Android 本地副本一致', () => {
  const common = fs.readFileSync(path.join(STATIC, 'common.css'), 'utf8');
  for (const token of [
    '--modal-w-confirm',
    '--modal-w-form',
    '--modal-w-editor',
    '--modal-w-reader',
    '--modal-w-showcase',
    '--modal-measure',
    '--modal-close-size',
  ]) {
    assert.ok(common.includes(token), `common.css 应定义 ${token}`);
  }
  assert.match(common, /@media\s*\(orientation:\s*portrait\)\s*and\s*\(min-width:\s*769px\)/);
  assert.equal(
    fs.readFileSync(ANDROID_COMMON, 'utf8'),
    common,
    'Android 本地副本 AionApp/.../common.css 必须与主站一致'
  );
});

test('家庭动态明信片仅在多图时启用多图网格，单张相册图不再被压窄', () => {
  const html = fs.readFileSync(path.join(STATIC, 'family-dynamics.html'), 'utf8');
  assert.match(html, /imgContainer\.classList\.toggle\('album-preview',safeImages\.length>1\)/);
  assert.match(html, /imgContainer\.dataset\.imageCount=String\(safeImages\.length\)/);
  assert.match(html, /\.detail-images\.album-preview:has\(>\s*img:only-child\)/);
});

test('记忆库原生 dialog 解除浏览器默认 max-width 限制并保留软键盘适配', () => {
  const css = fs.readFileSync(path.join(STATIC, 'memory-library.css'), 'utf8');
  assert.match(css, /dialog\{[^}]*max-width:\s*none/);
  assert.match(css, /dialog\[open\]\{[^}]*max-height:\s*calc\(var\(--dialog-height,100dvh\)\s*-\s*16px\)/);
  assert.match(css, /@media\(max-height:\s*540px\)/);
});

test('爱的印记礼物详情接入统一图片灯箱、保留删除二次确认并解除 380px 窄上限', () => {
  const gift = fs.readFileSync(path.join(STATIC, 'gift.html'), 'utf8');
  assert.match(gift, /\/static\/image-viewer\.js\?v=/);
  assert.match(gift, /AionImageViewer\.openFromElement\(this\)/);
  assert.match(gift, /askDelete\('/);
  assert.match(gift, /confirmOverlay/);
  assert.doesNotMatch(gift, /\.gift-detail-box\s*\{[^}]*max-width:\s*380px/);
});

test('首页、通用样式与聊天页的收礼揭晓弹窗同步解除 320px/360px 窄上限', () => {
  for (const name of ['common.css', 'home-popups.css', 'chat.css']) {
    const css = fs.readFileSync(path.join(STATIC, name), 'utf8');
    assert.doesNotMatch(css, /\.gift-reveal\s*\{[^}]*max-width:\s*360px/, `${name} 不应继续锁死 360px`);
    assert.doesNotMatch(css, /\.gift-image\s*\{[^}]*max-width:\s*320px/, `${name} 不应继续锁死 320px`);
  }
});
