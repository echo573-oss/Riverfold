const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const panelApi = require(path.join(__dirname, 'static', 'worldbook-versions.js'));

function createMockElement(tagName = 'div') {
  const listeners = new Map();
  const children = [];
  const attrs = new Map();
  const el = {
    tagName: tagName.toUpperCase(),
    value: '',
    textContent: '',
    hidden: false,
    disabled: false,
    open: false,
    className: '',
    _innerHTML: '',
    children,
    setAttribute(name, value) {
      attrs.set(name, String(value));
    },
    getAttribute(name) {
      return attrs.get(name) ?? null;
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    async trigger(type, event = {}) {
      const list = listeners.get(type) || [];
      for (const fn of list) {
        await fn(event);
      }
    },
    append(node) {
      children.push(node);
    },
    remove() {
      el.open = false;
    },
    showModal() {
      el.open = true;
    },
    close() {
      el.open = false;
    },
    querySelector(selector) {
      return el._queryMap?.[selector] || null;
    },
    querySelectorAll(selector) {
      return el._queryAllMap?.[selector] || [];
    },
  };
  return el;
}

function createBarRoot() {
  const select = createMockElement('select');
  const badge = createMockElement('span');
  const saveAsBtn = createMockElement('button');
  const manageBtn = createMockElement('button');
  const root = createMockElement('div');
  Object.defineProperty(root, 'innerHTML', {
    get() {
      return root._innerHTML;
    },
    set(html) {
      root._innerHTML = String(html);
      const selectedMatch = root._innerHTML.match(/<option value="([^"]+)" selected>/);
      select.value = selectedMatch ? selectedMatch[1] : '';
      select._listenersReset?.();
      // 每次重新渲染替换为干净的新控件节点，避免重复绑定
      const nextSelect = createMockElement('select');
      nextSelect.value = selectedMatch ? selectedMatch[1] : '';
      const nextBadge = createMockElement('span');
      nextBadge.hidden = true;
      const nextSaveAs = createMockElement('button');
      const nextManage = createMockElement('button');
      root._queryMap = {
        '#wbVersionSelect': nextSelect,
        '#wbVersionStateBadge': nextBadge,
        '#wbVersionSaveAsBtn': nextSaveAs,
        '#wbVersionManageBtn': nextManage,
      };
      root._queryAllMap = {
        '.wb-version-btn': [nextSaveAs, nextManage],
      };
    },
  });
  return root;
}

test('snapshotSignature normalizes key order and whitespace', () => {
  const sigA = panelApi.snapshotSignature({
    ai_name: ' 岚 ',
    user_name: '知',
    system_prompt_enabled: true,
    ai_persona_sections: { b: '2', a: '1 ' },
    user_persona_sections: { basic_profile: 'hello' },
  });
  const sigB = panelApi.snapshotSignature({
    ai_name: '岚',
    user_name: '知',
    system_prompt_enabled: true,
    ai_persona_sections: { a: '1', b: '2' },
    user_persona_sections: { basic_profile: 'hello' },
  });
  assert.equal(sigA, sigB);
});

test('save-as creates new version, applies returned worldbook, and resets dirty badge', async () => {
  const rootEl = createBarRoot();
  const requests = [];
  const applied = [];
  const notices = [];
  let dirty = true;

  const panel = panelApi.mount({
    rootEl,
    modalEl: null,
    request: async (method, url, body) => {
      requests.push({ method, url, body });
      if (method === 'GET' && url === '/api/worldbook/versions') {
        return {
          active_version_id: 'v1',
          active_diverged: false,
          versions: [{ id: 'v1', name: '默认版本', is_active: true }],
        };
      }
      if (method === 'POST' && url === '/api/worldbook/versions') {
        return {
          ok: true,
          version: { id: 'v2', name: body.name, is_active: true },
          worldbook: { ai_name: '岚·新', user_name: '知', system_prompt_enabled: true },
          state: {
            active_version_id: 'v2',
            active_diverged: false,
            versions: [
              { id: 'v1', name: '默认版本', is_active: false },
              { id: 'v2', name: body.name, is_active: true },
            ],
          },
        };
      }
      throw new Error(`Unexpected request: ${method} ${url}`);
    },
    notify: msg => notices.push(msg),
    confirmDialog: async () => true,
    promptDialog: async () => '精简版',
    getFormSnapshot: () => ({ ai_name: '岚·新', user_name: '知', system_prompt_enabled: true }),
    applyWorldbook: wb => applied.push(wb),
    hasUnsavedChanges: () => dirty,
    markSaved: () => { dirty = false; },
  });

  await panel.load();
  assert.equal(rootEl.querySelector('#wbVersionStateBadge').hidden, false);
  assert.equal(rootEl.querySelector('#wbVersionStateBadge').textContent, '未保存');

  await rootEl.querySelector('#wbVersionSaveAsBtn').trigger('click');
  assert.equal(requests.length, 2);
  assert.equal(requests[1].method, 'POST');
  assert.equal(requests[1].body.name, '精简版');
  assert.equal(applied.length, 1);
  assert.equal(applied[0].ai_name, '岚·新');
  assert.equal(dirty, false);
  assert.equal(rootEl.querySelector('#wbVersionSelect').value, 'v2');
  assert.equal(rootEl.querySelector('#wbVersionStateBadge').hidden, true);
  assert.match(notices[notices.length - 1], /精简版/);
});

test('switching version prompts when dirty and restores selection if cancelled', async () => {
  const rootEl = createBarRoot();
  const requests = [];
  const notices = [];
  let confirmResult = false;
  let dirty = true;

  const panel = panelApi.mount({
    rootEl,
    modalEl: null,
    request: async (method, url, body) => {
      requests.push({ method, url, body });
      if (method === 'GET') {
        return {
          active_version_id: 'v1',
          active_diverged: false,
          versions: [
            { id: 'v1', name: '日常版', is_active: true },
            { id: 'v2', name: '测试版', is_active: false },
          ],
        };
      }
      if (method === 'POST' && url === '/api/worldbook/versions/v2/activate') {
        return {
          ok: true,
          worldbook: { ai_name: '测试AI', user_name: '知', system_prompt_enabled: false },
          backup_version: { id: 'v3', name: '切换前备份 01-01 11:20' },
          state: {
            active_version_id: 'v2',
            active_diverged: false,
            versions: [
              { id: 'v1', name: '日常版', is_active: false },
              { id: 'v2', name: '测试版', is_active: true },
              { id: 'v3', name: '切换前备份 01-01 11:20', is_active: false },
            ],
          },
        };
      }
      throw new Error(`Unexpected request: ${method} ${url}`);
    },
    notify: msg => notices.push(msg),
    confirmDialog: async () => confirmResult,
    promptDialog: async () => null,
    getFormSnapshot: () => ({}),
    applyWorldbook: () => {},
    hasUnsavedChanges: () => dirty,
    markSaved: () => { dirty = false; },
  });

  await panel.load();
  const select = rootEl.querySelector('#wbVersionSelect');
  select.value = 'v2';
  await select.trigger('change');
  assert.equal(requests.length, 1, '取消确认后不应发出切换请求');
  assert.equal(select.value, 'v1', '取消后下拉框应恢复为原版本');

  confirmResult = true;
  select.value = 'v2';
  await select.trigger('change');
  assert.equal(requests.length, 2);
  assert.equal(requests[1].url, '/api/worldbook/versions/v2/activate');
  assert.equal(rootEl.querySelector('#wbVersionSelect').value, 'v2');
  assert.match(notices[notices.length - 1], /自动备份为/);
});
