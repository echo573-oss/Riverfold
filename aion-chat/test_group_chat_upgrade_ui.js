'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const STATIC = path.join(__dirname, 'static');
const UPGRADE_JS = fs.readFileSync(path.join(STATIC, 'group-chat-upgrade.js'), 'utf8');
const CHATROOM_HTML = fs.readFileSync(path.join(STATIC, 'chatroom.html'), 'utf8');
const CHATROOM_JS = fs.readFileSync(path.join(STATIC, 'chatroom.js'), 'utf8');

function makeElement(id = '') {
  const classes = new Set();
  return {
    id,
    hidden: false,
    value: '',
    textContent: '',
    innerHTML: '',
    disabled: false,
    style: {},
    classList: {
      add: c => classes.add(c),
      remove: c => classes.delete(c),
      toggle: (c, force) => (force === undefined ? (classes.has(c) ? classes.delete(c) : classes.add(c)) : (force ? classes.add(c) : classes.delete(c))),
      contains: c => classes.has(c),
    },
    querySelectorAll: () => [],
    closest: () => null,
  };
}

function loadUpgrade(elements = {}) {
  const byId = new Map(Object.entries(elements));
  const sandbox = {
    window: null,
    document: {
      getElementById: id => byId.get(id) || null,
      addEventListener: () => {},
      querySelectorAll: () => [],
    },
    fetch: async () => ({ ok: true, json: async () => ({}) }),
    api: async () => ({}),
    toast: () => {},
    encodeURIComponent,
  };
  sandbox.window = sandbox;
  vm.runInNewContext(UPGRADE_JS, sandbox, { filename: 'group-chat-upgrade.js' });
  return sandbox;
}

test('group-chat-upgrade.js generates neutral SVG avatar and syncs anonymous banner', () => {
  const banner = makeElement('gcAnonymousBanner');
  banner.hidden = true;
  const info = makeElement('gcAnonymousBannerInfo');
  const ctx = loadUpgrade({ gcAnonymousBanner: banner, gcAnonymousBannerInfo: info });

  const url = ctx.GroupChatUpgrade.anonymousAvatarDataUrl('匿名B');
  assert.ok(url.startsWith('data:image/svg+xml;charset=utf-8,'));
  assert.ok(decodeURIComponent(url).includes('>B<'));

  ctx.GroupChatUpgrade.syncRoomBanner({
    id: 'r1',
    type: 'group',
    group_options: {
      anonymous: { active: true, self_alias: '匿名C', participant_aliases: ['匿名A', '匿名B', '匿名C'] },
    },
  });
  assert.equal(banner.hidden, false);
  assert.ok(info.innerHTML.includes('匿名C'));
  assert.ok(info.innerHTML.includes('3'));

  ctx.GroupChatUpgrade.syncRoomBanner({ id: 'r1', type: 'group', group_options: { anonymous: null } });
  assert.equal(banner.hidden, true);
});

test('renderGroupSettings populates speak_mode, length_preset, scene_context and anonymous state', () => {
  const els = {
    gcGroupSettingsBlock: makeElement('gcGroupSettingsBlock'),
    setGroupSpeakMode: makeElement('setGroupSpeakMode'),
    setGroupLengthPreset: makeElement('setGroupLengthPreset'),
    setGroupSceneContext: makeElement('setGroupSceneContext'),
    gcAnonStatusText: makeElement('gcAnonStatusText'),
    gcAnonToggleBtn: makeElement('gcAnonToggleBtn'),
    gcAnonymousBanner: makeElement('gcAnonymousBanner'),
    gcAnonymousBannerInfo: makeElement('gcAnonymousBannerInfo'),
    gcMembersList: makeElement('gcMembersList'),
    gcAddMemberSelect: makeElement('gcAddMemberSelect'),
    gcAddMemberBtn: makeElement('gcAddMemberBtn'),
  };
  const ctx = loadUpgrade(els);

  ctx.GroupChatUpgrade.renderGroupSettings({
    id: 'g1',
    type: 'group',
    group_options: {
      speak_mode: 'independent',
      length_preset: 'chat',
      scene_context: '今晚聊聊威尼斯悬疑故事',
      anonymous: { active: true, self_alias: '匿名A', participant_aliases: ['匿名A', '匿名B'] },
    },
  });
  assert.equal(els.gcGroupSettingsBlock.hidden, false);
  assert.equal(els.setGroupSpeakMode.value, 'independent');
  assert.equal(els.setGroupLengthPreset.value, 'chat');
  assert.equal(els.setGroupSceneContext.value, '今晚聊聊威尼斯悬疑故事');
  assert.equal(els.gcAnonToggleBtn.textContent, '揭晓身份');
  assert.deepEqual({ ...ctx.GroupChatUpgrade.readGroupSettingsInputs() }, {
    speak_mode: 'independent',
    length_preset: 'chat',
    scene_context: '今晚聊聊威尼斯悬疑故事',
  });

  // 单聊窗口隐藏群聊专属设置块
  ctx.GroupChatUpgrade.renderGroupSettings({ id: 'd1', type: 'connor_1v1' });
  assert.equal(els.gcGroupSettingsBlock.hidden, true);
});

test('chatroom.html and chatroom.js wire free grouping, anonymous, independent SSE and reflect UI without native dialogs', () => {
  for (const needle of [
    'id="gcAnonymousBanner"',
    'id="gcGroupSettingsBlock"',
    'id="setGroupSpeakMode"',
    'id="setGroupLengthPreset"',
    'id="setGroupSceneContext"',
    'id="gcCreateGroupOverlay"',
    'id="gcReflectOverlay"',
    'group-chat-upgrade.js',
    'group-chat-upgrade.css',
  ]) {
    assert.ok(CHATROOM_HTML.includes(needle), `chatroom.html missing ${needle}`);
  }
  for (const needle of [
    'crIsAnonymousSender',
    "case 'independent_start':",
    "case 'independent_progress':",
    "case 'independent_reveal':",
    "case 'resident_skipped':",
    'chatroom_anonymous_revealed',
  ]) {
    assert.ok(CHATROOM_JS.includes(needle), `chatroom.js missing ${needle}`);
  }
  assert.doesNotMatch(UPGRADE_JS, /\b(?:alert|confirm|prompt)\s*\(/, 'group-chat-upgrade.js must not use native dialogs');
});
