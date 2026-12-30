'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function loadCellarBar({ fetchImpl, confirmImpl = async () => true } = {}) {
  const src = fs.readFileSync(
    path.join(__dirname, 'cellar', 'static', 'cellar-bar.js'),
    'utf8',
  );
  const hostListeners = {};
  const host = {
    innerHTML: '',
    addEventListener(type, fn) {
      hostListeners[type] = fn;
    },
    closest() {
      return null;
    },
    querySelector() {
      return null;
    },
  };
  const windowObj = {
    addEventListener() {},
    aionConfirm: confirmImpl,
  };
  const sandbox = {
    window: windowObj,
    fetch: fetchImpl || (async () => ({ ok: true, json: async () => ({}) })),
    ResizeObserver: undefined,
    encodeURIComponent,
    console,
  };
  vm.runInNewContext(src, sandbox, { filename: 'cellar-bar.js' });
  return { bar: windowObj.AionCellarBar, host, hostListeners };
}

test('stripCommands 剥离酒窖饮酒与醉态更新指令及流式半截标签', () => {
  const { bar } = loadCellarBar();
  assert.equal(
    bar.stripCommands('来一杯清酒陪你。[CELLAR:drink|清酒][CELLAR:toast|知]'),
    '来一杯清酒陪你。',
  );
  assert.equal(
    bar.stripCommands('写好了[CELLAR_PROFILE_UPDATE]{"微醺":"很安静"}[/CELLAR_PROFILE_UPDATE]晚安'),
    '写好了晚安',
  );
  assert.equal(
    bar.stripCommands('正在倒酒[CELLAR:drink|威士忌'),
    '正在倒酒',
  );
});

test('停用酒窖或无活跃酒局时酒桌容器完全为空不占空间', async () => {
  const { bar, host } = loadCellarBar({
    fetchImpl: async () => ({
      ok: true,
      json: async () => ({ ok: true, enabled: false, session: null }),
    }),
  });
  bar.bind({
    host,
    getContext: () => ({ space_type: 'private_chat', space_id: 'conv_1' }),
    onNotify: () => {},
  });
  await bar.refresh();
  assert.equal(host.innerHTML, '');
});

test('活跃酒局渲染紧凑顶条并可按需展开与散场收起', async () => {
  let endedCalled = false;
  const activeSession = {
    id: 'csess_1',
    title: '知 · 岚 的酒局',
    status: 'active',
    space_type: 'private_chat',
    space_id: 'conv_1',
    cups: [
      { actor_id: 'user', name: '知', in_seat: true, current_drink_id: 'drink_peach_juice', current_drink_name: '桃汁', offered_drink_name: '', drinks_count: 1, intoxication: null },
      { actor_id: 'aion', name: '岚', in_seat: true, current_drink_id: 'drink_sake', current_drink_name: '清酒', offered_drink_name: '', drinks_count: 1, intoxication: { tier_label: '微醺', level: 1.4, is_sober: false } },
    ],
  };

  const { bar, host, hostListeners } = loadCellarBar({
    fetchImpl: async (url) => {
      if (url.includes('/sessions/active')) {
        return { ok: true, json: async () => ({ ok: true, enabled: true, session: activeSession }) };
      }
      if (url.includes('/drinks')) {
        return { ok: true, json: async () => ({ ok: true, enabled: true, drinks: [{ id: 'drink_peach_juice', name: '桃汁', std_units: 0 }] }) };
      }
      if (url.includes('/end')) {
        endedCalled = true;
        return { ok: true, json: async () => ({ ok: true, session: { ...activeSession, status: 'ended' } }) };
      }
      return { ok: true, json: async () => ({ ok: true }) };
    },
  });

  bar.bind({
    host,
    getContext: () => ({ space_type: 'private_chat', space_id: 'conv_1' }),
    onNotify: () => {},
  });
  await bar.refresh();

  assert.match(host.innerHTML, /不知归/);
  assert.match(host.innerHTML, /岚:清酒·微醺/);
  assert.match(host.innerHTML, /class="cellar-bar-body" hidden/);

  // 点击展开
  await hostListeners.click({
    target: { closest: sel => (sel === '[data-cellar-toggle]' ? {} : null) },
  });
  assert.doesNotMatch(host.innerHTML, /class="cellar-bar-body" hidden/);

  // 点击散场后收起清空
  await hostListeners.click({
    target: { closest: sel => (sel === '[data-cellar-end]' ? {} : null) },
  });
  assert.equal(endedCalled, true);
  assert.equal(host.innerHTML, '');
});
