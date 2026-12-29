(() => {
  const el = id => document.getElementById(id);
  const room = new URLSearchParams(location.search).get('room');
  const endpoint = '/api/chatroom/rooms/' + encodeURIComponent(room || '') + '/life-memories';
  const dialog = el('card');
  const date = seconds => new Date(seconds * 1000).toLocaleDateString('zh-CN');
  const meta = card => [card.category, date(card.source_end_ts), card.valid ? '' : '已失效'].filter(Boolean).join(' · ');
  const scenariosLabel = card => (card.category === '事务记录' ? '检索词' : '适用场景');
  let page = 1, category = '', pageCount = 1;
  let listTicket = 0, detailTicket = 0, searchTimer, selected = null, busy = false;

  function resizeCard() {
    const viewport = window.visualViewport;
    let top = viewport?.offsetTop || 0;
    let bottom = top + (viewport?.height || innerHeight);
    if (window.frameElement && window.parent.visualViewport) {
      const parentViewport = window.parent.visualViewport;
      const frameTop = window.frameElement.getBoundingClientRect().top;
      top = Math.max(top, parentViewport.offsetTop - frameTop);
      bottom = Math.min(bottom, parentViewport.offsetTop + parentViewport.height - frameTop);
    }
    dialog.style.setProperty('--dialog-top', top + 'px');
    dialog.style.setProperty('--dialog-height', Math.max(0, bottom - top) + 'px');
  }

  function renderList(result) {
    pageCount = Math.max(1, Math.ceil(result.total / result.page_size));
    el('pages').textContent = page + ' / ' + pageCount + ' 页';
    el('count').textContent = result.total + ' 张';
    el('prev').disabled = page <= 1;
    el('next').disabled = page >= pageCount;
    el('categories').replaceChildren(...['', ...result.categories].map(name => {
      const button = document.createElement('button');
      button.className = 'chip';
      button.textContent = name || '全部';
      button.setAttribute('aria-pressed', String(category === name));
      button.onclick = () => { category = name; page = 1; loadList(); };
      return button;
    }));
    const list = el('list');
    list.innerHTML = result.items.map(card =>
      '<article class="entry"><button type="button" class="entry-open" data-card="' + escHtml(card.id) + '">' +
      '<span class="entry-head">' + escHtml(meta(card)) + '</span>' +
      '<span class="entry-title">' + escHtml(card.title) + '</span>' +
      '<span class="entry-foot">' + escHtml(card.scenarios) + '</span></button></article>'
    ).join('') || '<p class="empty">没有符合条件的生活记忆</p>';
    list.scrollTop = 0;
  }

  async function loadList() {
    const ticket = ++listTicket;
    clearTimeout(searchTimer);
    el('status').textContent = '正在读取…';
    const params = new URLSearchParams({ category, page, q: el('search').value.trim(), order: el('order').value });
    try {
      const result = await api('GET', endpoint + '?' + params);
      if (ticket !== listTicket) return;
      if (page > 1 && !result.items.length) {
        page = Math.max(1, Math.ceil(result.total / result.page_size));
        return loadList();
      }
      el('status').textContent = '';
      renderList(result);
    } catch (error) {
      if (ticket !== listTicket) return;
      el('list').replaceChildren();
      el('count').textContent = '';
      el('prev').disabled = el('next').disabled = true;
      el('status').textContent = error.message;
    }
  }

  function setEditing(editing) {
    el('cardRead').hidden = editing;
    el('saveCard').hidden = !editing;
    el('editForm').hidden = !editing;
    el('editCard').hidden = el('removeCard').hidden = editing;
  }

  async function openCard(id) {
    const ticket = ++detailTicket;
    selected = null;
    setEditing(false);
    el('cardRead').hidden = el('removeCard').hidden = el('editCard').hidden = true;
    el('detailTitle').textContent = '生活记忆';
    el('cardError').textContent = '正在读取…';
    resizeCard();
    if (!dialog.open) dialog.showModal();
    try {
      const { item, sources, missing_sources: missing } = await api('GET', endpoint + '/' + encodeURIComponent(id));
      if (ticket !== detailTicket || !dialog.open) return;
      selected = item;
      el('detailTitle').textContent = item.title;
      el('cardMeta').textContent = meta(item);
      el('cardText').textContent = item.content;
      el('cardScenarios').textContent = item.scenarios ? scenariosLabel(item) + '：' + item.scenarios : '';
      el('sourcesBox').open = false;
      el('sources').innerHTML = sources.map(source =>
        '<div class="quote"><div class="quote-head"><time>' +
        escHtml(new Date(source.created_at * 1000).toLocaleString('zh-CN')) +
        '</time></div><p>' + escHtml(source.content) + '</p></div>'
      ).join('') + (missing ? '<p class="note">' + missing + ' 条原消息已改动、删除或不可查看。</p>' : '');
      el('cardError').textContent = '';
      setEditing(false);
    } catch (error) {
      if (ticket === detailTicket && dialog.open) el('cardError').textContent = error.message;
    }
  }

  async function mutate(method, body) {
    const card = selected;
    if (!card || busy) return;
    const ticket = detailTicket;
    const url = endpoint + '/' + encodeURIComponent(card.id);
    busy = true;
    el('saveCard').disabled = el('removeCard').disabled = true;
    try {
      await api(method, method === 'DELETE' ? url + '?revision=' + card.revision : url, body);
      if (ticket === detailTicket && dialog.open) dialog.close();
      loadList();
    } catch (error) {
      if (ticket === detailTicket && dialog.open) el('cardError').textContent = error.message;
    } finally {
      busy = false;
      el('saveCard').disabled = el('removeCard').disabled = false;
    }
  }

  el('back').onclick = navigateSubPageBack;
  window.visualViewport?.addEventListener('resize', resizeCard);
  if (window.frameElement) {
    const viewport = window.parent.visualViewport;
    viewport?.addEventListener('resize', resizeCard);
    window.addEventListener('pagehide', () => viewport?.removeEventListener('resize', resizeCard), { once: true });
  }
  el('search').oninput = () => {
    ++listTicket;
    clearTimeout(searchTimer);
    page = 1;
    searchTimer = setTimeout(loadList, 230);
  };
  el('order').onchange = () => { page = 1; loadList(); };
  el('prev').onclick = () => { if (page > 1) { --page; loadList(); } };
  el('next').onclick = () => { if (page < pageCount) { ++page; loadList(); } };
  el('list').onclick = event => {
    const button = event.target.closest('[data-card]');
    if (button) openCard(button.dataset.card);
  };
  dialog.addEventListener('close', () => { if (!dialog.open) { ++detailTicket; selected = null; } });
  el('closeCard').onclick = () => dialog.close();
  el('editCard').onclick = () => {
    if (!selected) return;
    el('editTitle').value = selected.title;
    el('editText').value = selected.content;
    el('editScenariosLabel').textContent = scenariosLabel(selected);
    el('editScenarios').value = selected.scenarios;
    setEditing(true);
    el('editTitle').focus();
  };
  el('editForm').onsubmit = event => {
    event.preventDefault();
    if (!selected) return;
    const title = el('editTitle').value.trim();
    const content = el('editText').value.trim();
    if (!title || !content) {
      el('cardError').textContent = '标题和正文不能为空';
      return;
    }
    mutate('PUT', { title, content, scenarios: el('editScenarios').value.trim(), revision: selected.revision });
  };
  el('removeCard').onclick = async () => {
    const card = selected;
    if (!card || busy) return;
    const confirmed = await aionConfirm('只删除这张生活记忆卡，聊天原文、事务日记和提醒会保留。',
      { title: '删除生活记忆', confirmText: '删除', danger: true });
    if (confirmed && selected === card && dialog.open) await mutate('DELETE');
  };
  if (room) loadList();
  else el('status').textContent = '请从管家私聊打开生活记忆。';
})();
