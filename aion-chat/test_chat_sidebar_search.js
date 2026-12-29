const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const SidebarSearch = require('./static/chat-sidebar-search.js');

const chatHtml = fs.readFileSync(path.join(__dirname, 'static/chat.html'), 'utf8');
const chatroomHtml = fs.readFileSync(path.join(__dirname, 'static/chatroom.html'), 'utf8');
const chatJs = fs.readFileSync(path.join(__dirname, 'static/chat.js'), 'utf8');
const chatroomJs = fs.readFileSync(path.join(__dirname, 'static/chatroom.js'), 'utf8');

test('侧栏搜索入口位置：私聊在文件夹按钮左侧，聊天室在侧栏顶栏且两页均接入共享脚本', () => {
  const searchIdx = chatHtml.indexOf('openPrivateSidebarSearch(this)');
  const folderIdx = chatHtml.indexOf('openFileManager()');
  const newConvIdx = chatHtml.indexOf('newConversation()');
  assert.ok(newConvIdx > 0 && searchIdx > newConvIdx, '私聊搜索按钮应位于“+ 新对话”之后');
  assert.ok(folderIdx > searchIdx, '私聊搜索按钮应位于文件夹按钮左侧');
  assert.match(chatHtml, /chat-sidebar-search\.js\?v=/);

  const crCreateIdx = chatroomHtml.indexOf("createRoom('connor_1v1')");
  const crSearchIdx = chatroomHtml.indexOf('openChatroomSidebarSearch(this)');
  assert.ok(crCreateIdx > 0 && crSearchIdx > crCreateIdx, '聊天室搜索按钮应位于侧栏顶栏右侧');
  assert.match(chatroomHtml, /chat-sidebar-search\.js\?v=/);

  assert.match(chatJs, /privateSidebarSearch\?\.isOpen\?\.\(\)/);
  assert.match(chatroomJs, /chatroomSidebarSearch\?\.isOpen\?\.\(\)/);
});

test('buildSearchUrl 按来源与当前对话范围组装查询参数', () => {
  assert.equal(
    SidebarSearch.buildSearchUrl({ keyword: '草莓蛋糕', source: 'aion_private', scope: 'all', currentTargetId: 'c1' }),
    '/api/search/messages?q=%E8%8D%89%E8%8E%93%E8%9B%8B%E7%B3%95&limit=60&source=aion_private'
  );
  assert.equal(
    SidebarSearch.buildSearchUrl({ keyword: '草莓蛋糕', source: 'aion_private', scope: 'current', currentTargetId: 'c1' }),
    '/api/search/messages?q=%E8%8D%89%E8%8E%93%E8%9B%8B%E7%B3%95&limit=60&source=aion_private&target_id=c1'
  );
  assert.equal(
    SidebarSearch.buildSearchUrl({ keyword: '夜宵', source: 'direct', scope: 'current', currentTargetId: 'r9', limit: 30 }),
    '/api/search/messages?q=%E5%A4%9C%E5%AE%B5&limit=30&source=direct&target_id=r9'
  );
});

test('matchTargets 与 highlightFirst 忽略大小写并安全转义 HTML', () => {
  const matched = SidebarSearch.matchTargets([
    { id: '1', title: 'Astra 日常', msgCount: 12 },
    { id: '2', title: '周末计划', msgCount: 5 },
    { id: '3', title: '和 astra 聊音乐', msgCount: 3 },
  ], 'ASTRA');
  assert.deepEqual(matched.map(x => x.id), ['1', '3']);

  const highlighted = SidebarSearch.highlightFirst('<script>Astra</script>', 'astra');
  assert.equal(highlighted, '&lt;script&gt;<mark>Astra</mark>&lt;/script&gt;');

  const longText = '甲'.repeat(60) + '关键词' + '乙'.repeat(130);
  const snippet = SidebarSearch.buildSnippet(longText, '关键词');
  assert.ok(snippet.startsWith('…') && snippet.endsWith('…'));
  assert.ok(snippet.includes('关键词'));
});

test('create 控制器支持范围切换、输入法防误触、竞态丢弃与点击跳转', async () => {
  function makeClassList(initial = []) {
    const set = new Set(initial);
    return {
      add: (...cls) => cls.forEach(c => set.add(c)),
      remove: (...cls) => cls.forEach(c => set.delete(c)),
      toggle: (c, force) => {
        const next = force === undefined ? !set.has(c) : Boolean(force);
        if (next) set.add(c); else set.delete(c);
        return next;
      },
      contains: c => set.has(c),
    };
  }

  function makeEl(tag = 'div') {
    const listeners = new Map();
    const el = {
      tagName: tag.toUpperCase(),
      className: '',
      classList: makeClassList(),
      dataset: {},
      attributes: {},
      hidden: false,
      disabled: false,
      value: '',
      textContent: '',
      _innerHTML: '',
      children: [],
      focused: false,
      set innerHTML(val) { this._innerHTML = String(val); },
      get innerHTML() { return this._innerHTML; },
      setAttribute(k, v) { this.attributes[k] = String(v); },
      getAttribute(k) { return this.attributes[k]; },
      addEventListener(type, fn) {
        if (!listeners.has(type)) listeners.set(type, []);
        listeners.get(type).push(fn);
      },
      dispatch(type, event = {}) {
        const list = listeners.get(type) || [];
        for (const fn of list) fn(event);
      },
      focus() { this.focused = true; },
      select() {},
      remove() {},
      appendChild(child) { this.children.push(child); return child; },
      querySelector(sel) { return el._queryMap?.[sel] || null; },
    };
    return el;
  }

  const formEl = makeEl('form');
  const inputEl = makeEl('input');
  const clearBtn = makeEl('button');
  const closeBtn = makeEl('button');
  const scopesWrap = makeEl('div');
  const scopeAllBtn = makeEl('button');
  scopeAllBtn.dataset.searchScope = 'all';
  const scopeCurrentBtn = makeEl('button');
  scopeCurrentBtn.dataset.searchScope = 'current';
  const metaEl = makeEl('div');
  const resultsEl = makeEl('div');

  const docListeners = new Map();
  const fakeDoc = {
    body: { appendChild() {} },
    activeElement: null,
    createElement() {
      const overlay = makeEl('div');
      overlay._queryMap = {
        '.sidebar-search-head': formEl,
        '.sidebar-search-input': inputEl,
        '.sidebar-search-clear': clearBtn,
        '.sidebar-search-close': closeBtn,
        '.sidebar-search-scopes': scopesWrap,
        '[data-search-scope="all"]': scopeAllBtn,
        '[data-search-scope="current"]': scopeCurrentBtn,
        '.sidebar-search-meta': metaEl,
        '.sidebar-search-results': resultsEl,
      };
      return overlay;
    },
    addEventListener(type, fn) {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
    },
  };

  const fetchedUrls = [];
  const selectedTargets = [];
  const selectedMessages = [];
  let resolveFirst;

  const ctrl = SidebarSearch.create({
    document: fakeDoc,
    debounceMs: 0,
    getContext: () => ({
      source: 'group',
      allLabel: '全部群聊',
      currentLabel: '当前聊天室',
      currentTargetId: 'room_1',
      items: [{ id: 'room_1', title: '小家群聊', msgCount: 18 }],
    }),
    fetch: url => {
      fetchedUrls.push(url);
      if (fetchedUrls.length === 1) {
        return new Promise(resolve => {
          resolveFirst = () => resolve({
            ok: true,
            json: async () => ({ items: [{ id: 'stale', target_id: 'room_1', content: '旧结果' }] }),
          });
        });
      }
      return Promise.resolve({
        ok: true,
        json: async () => ({
          items: [{ id: 'm2', target_id: 'room_1', target_title: '小家群聊', speaker_name: '岚', content: '一起吃草莓蛋糕', created_at: 1700000000 }],
        }),
      });
    },
    onSelectTarget: id => selectedTargets.push(id),
    onSelectMessage: item => selectedMessages.push(item),
  });

  ctrl.open();
  assert.equal(ctrl.isOpen(), true);
  assert.equal(scopeAllBtn.textContent, '全部群聊');
  assert.equal(scopeCurrentBtn.textContent, '当前聊天室');

  // 中文输入法组合期间输入不发起搜索
  inputEl.dispatch('compositionstart');
  inputEl.value = 'caomei';
  inputEl.dispatch('input');
  assert.equal(fetchedUrls.length, 0);
  inputEl.dispatch('compositionend');

  // 第一次搜索挂起，再发起第二次搜索并先返回，确保旧响应被丢弃
  inputEl.value = '旧词';
  const p1 = ctrl.search();
  inputEl.value = '草莓蛋糕';
  const p2 = ctrl.search();
  await p2;
  resolveFirst();
  await p1;

  assert.equal(fetchedUrls.length, 2);
  assert.match(resultsEl.innerHTML, /<mark>草莓蛋糕<\/mark>/);
  assert.doesNotMatch(resultsEl.innerHTML, /旧结果/);

  // 切换到“当前聊天室”范围后携带 target_id
  scopesWrap.dispatch('click', {
    target: { closest: () => scopeCurrentBtn },
  });
  await new Promise(r => setTimeout(r, 10));
  assert.match(fetchedUrls[fetchedUrls.length - 1], /source=group&target_id=room_1/);

  // 点击聊天记录项触发跳转并关闭搜索弹层
  resultsEl.dispatch('click', {
    target: {
      closest: sel => (sel === '[data-search-msg-idx]' ? { dataset: { searchMsgIdx: '0' } } : null),
    },
  });
  assert.equal(selectedMessages.length, 1);
  assert.equal(selectedMessages[0].id, 'm2');
  assert.equal(ctrl.isOpen(), false);
});
