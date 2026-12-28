'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const STATIC = path.join(__dirname, 'static');

function readStatic(name) {
  return fs.readFileSync(path.join(STATIC, name), 'utf8');
}

test('theme.css 定义普通子页暗色基准且不混入聊天星空紫蓝与全局 .field 泄漏', () => {
  const css = readStatic('theme.css');
  const match = css.match(/:root\[data-page-theme="subpage"\]\[data-theme="dark"\][^{]*\{([^}]*)\}/);
  assert.ok(match, 'theme.css 应定义 :root[data-page-theme="subpage"][data-theme="dark"]');
  const block = match[1];
  for (const token of [
    '--bg:', '--surface:', '--surface2:', '--border:', '--text:',
    '--accent:', '--accent-solid:', '--danger:', '--danger-solid:',
    '--theme-body-bg:', '--theme-topbar-bg:', '--theme-input-bg:', '--theme-toast-bg:',
    '--dialog-bg:', '--dialog-backdrop:',
  ]) {
    assert.ok(block.includes(token), `子页暗色基准应声明 ${token}`);
  }
  assert.doesNotMatch(block, /#050923|#8e6cff/i, '子页暗色基准不得混入聊天星空深蓝/亮紫');
  assert.doesNotMatch(
    css,
    /body\[data-theme="dark"\]\s+\.field\s+(?:input|select)/,
    'Seeky 的 .field 暗色规则必须限定在 .seeky-app 内，避免污染普通子页表单'
  );
  assert.match(css, /body\[data-theme="dark"\]\s+\.seeky-app\s+\.field\s+input/);
});

test('aion-dialog.css 与 common.css 通过语义变量承接子页暗色基准', () => {
  const dialog = readStatic('aion-dialog.css');
  assert.match(dialog, /background:\s*var\(--dialog-bg,/);
  assert.match(dialog, /background:\s*var\(--accent-solid,/);
  assert.match(dialog, /background:\s*var\(--danger-solid,/);
  const common = readStatic('common.css');
  assert.match(common, /\.btn-save\s*\{[^}]*var\(--accent-solid,/);
  assert.match(common, /\.toggle-switch\s+input:checked\s*\+\s*\.toggle-slider\s*\{[^}]*var\(--accent-solid,/);
});

test('theme.js 与 common.js 同步联动普通子页的 theme-color 元标签', () => {
  for (const name of ['theme.js', 'common.js']) {
    const js = readStatic(name);
    assert.match(js, /dataset\.pageTheme\s*===\s*'subpage'/, `${name} 应识别 data-page-theme="subpage"`);
    assert.match(js, /#1b1917/, `${name} 应为普通子页深色设置暖炭 theme-color`);
  }
});

test('首批记忆库系页面显式接入普通子页基准，保护页与未迁移旧页不受影响', () => {
  for (const adopted of ['memory.html', 'memory-mailbox.html', 'steward-life-memory.html']) {
    const html = readStatic(adopted);
    assert.match(html, /<html[^>]*data-page-theme="subpage"/, `${adopted} 应声明 data-page-theme="subpage"`);
  }
  for (const untouched of ['future-letters.html', 'diary.html', 'theater.html', 'chat.html', 'chatroom.html', 'settings.html']) {
    const html = readStatic(untouched);
    assert.doesNotMatch(html, /data-page-theme="subpage"/, `${untouched} 本轮不应擅自切换为普通子页基准`);
  }
});
