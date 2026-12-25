(function (root) {
  'use strict';

  // 设置页“居民”卡片：新增居民，改名字、头像、人格与线路，停用或重新入住。
  // 规则都在服务端（/api/residents）；这里只负责显示与提交，名字、人格一律按文本写入页面。
  const BASE = '/api/residents';

  function initialAvatar(id, name) {
    // 与聊天室没换头像时的兜底一致：名字首字，底色按居民 ID 固定。
    const initial = Array.from(String(name || '').trim())[0] || '居';
    let hash = 0;
    for (const ch of String(id || '')) hash = (hash * 31 + ch.charCodeAt(0)) >>> 0;
    const hue = hash % 360;
    const glyph = initial.replace(/[&<>"']/g, ch => `&#${ch.charCodeAt(0)};`);
    const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><circle cx="32" cy="32" r="32" fill="hsl(${hue},32%,58%)"/>`
      + `<text x="32" y="42" font-size="28" text-anchor="middle" fill="hsl(${hue},40%,96%)" font-family="sans-serif">${glyph}</text></svg>`;
    return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;
  }

  function mount(panel, request) {
    const doc = panel.ownerDocument;
    const list = panel.querySelector('#residentAdminList');
    const notice = panel.querySelector('#residentAdminNotice');
    const addButton = panel.querySelector('#residentAdminAdd');
    let data = null;
    let loading = null;
    let draftOpen = false;
    const expanded = new Set();

    const el = (tag, props = {}, children = []) => {
      const node = doc.createElement(tag);
      for (const [key, value] of Object.entries(props)) {
        if (key === 'className') node.className = value;
        else if (key === 'text') node.textContent = value;
        else if (key === 'dataset') Object.assign(node.dataset, value);
        else if (key in node && typeof value !== 'string') node[key] = value;
        else node.setAttribute(key, value);
      }
      for (const child of [].concat(children)) if (child) node.appendChild(child);
      return node;
    };

    const say = (target, text, failed = false) => {
      target.textContent = text || '';
      target.classList.toggle('is-error', !!failed);
    };

    function field(label, control, { full = false, hint = '' } = {}) {
      const id = `resident-${Math.random().toString(36).slice(2, 10)}`;
      control.id = id;
      return el('div', { className: full ? 'field full' : 'field' }, [
        el('label', { className: 'form-label', for: id, text: label }),
        control,
        hint ? el('p', { className: 'hint', text: hint }) : null,
      ]);
    }

    function routeSelect(current) {
      const select = el('select', { className: 'form-input' });
      select.appendChild(el('option', { value: '', text: '先不选' }));
      const routes = data?.routes || [];
      if (current && !routes.some(row => row.key === current)) {
        select.appendChild(el('option', { value: current, text: `${current}（现在不可用）`, disabled: true }));
      }
      for (const row of routes) {
        select.appendChild(el('option', { value: row.key, text: row.group ? `${row.key} · ${row.group}` : row.key }));
      }
      select.value = current || '';
      return select;
    }

    function statusLine(row) {
      const parts = [row.active ? '在住' : '停用', row.route_status.ok ? '线路可用' : row.route_status.message];
      if (row.rooms.group) parts.push(`${row.rooms.group} 个群聊`);
      if (row.rooms.direct) parts.push(`${row.rooms.direct} 个私聊`);
      return parts.join(' · ');
    }

    function openRouteSettings() {
      const target = doc.getElementById('customRoutesList')?.closest('details');
      if (!target) return;
      target.open = true;
      target.scrollIntoView({ behavior: 'smooth', block: 'start' });
      root.showToast?.('在这里添加线路，点底部“保存全部设置”后回到居民卡片就能选');
    }

    function routeTools(select, status) {
      const test = el('button', { type: 'button', className: 'ghost-btn', text: '测试线路' });
      const add = el('button', { type: 'button', className: 'ghost-btn', text: '添加线路' });
      test.addEventListener('click', async () => {
        if (!select.value) { say(status, '先选一条线路再测试', true); return; }
        test.disabled = true;
        test.textContent = '测试中…';
        say(status, '正在发一句很短的话试试…');
        try {
          const result = await request('POST', `${BASE}/route-test`, { route: select.value });
          say(status, result.message, !result.ok);
        } catch (error) {
          say(status, error.message || '测试没有完成，请稍后再试', true);
        } finally {
          test.disabled = false;
          test.textContent = '测试线路';
        }
      });
      add.addEventListener('click', openRouteSettings);
      return el('div', { className: 'resident-inline-actions' }, [test, add]);
    }

    // 线路下拉、说明、测试与添加按钮、测试结果放在同一栏，桌面和手机排法一致。
    function routeField(select, status, hint) {
      const box = field('聊天线路', select, { full: true, hint });
      box.append(routeTools(select, status), status);
      return box;
    }

    function personaInput(value) {
      const area = el('textarea', { className: 'form-input resident-persona', rows: 8 });
      area.value = value || '';
      area.maxLength = data?.limits?.persona || 20000;
      area.placeholder = '写下这位居民是谁、怎么说话、和你是什么关系……';
      return area;
    }

    function nameInput(value) {
      const input = el('input', { className: 'form-input', type: 'text', autocomplete: 'off' });
      input.value = value || '';
      input.maxLength = data?.limits?.name || 24;
      input.placeholder = '名字会显示在聊天里，群聊按名字点名';
      return input;
    }

    function draftCard() {
      const name = nameInput('');
      const persona = personaInput('');
      const route = routeSelect('');
      const routeStatus = el('p', { className: 'hint', role: 'status' });
      const status = el('p', { className: 'hint', role: 'status' });
      const save = el('button', { type: 'button', className: 'btn-save', text: '登记' });
      const cancel = el('button', { type: 'button', className: 'btn-cancel', text: '取消' });
      save.addEventListener('click', async () => {
        save.disabled = true;
        save.textContent = '登记中…';
        say(status, '');
        try {
          const created = await request('POST', BASE, { name: name.value, persona: persona.value, route: route.value });
          draftOpen = false;
          expanded.add(created.id);
          await load();
          root.showToast?.(data.admission_open ? '已登记，配好线路后点“入住”' : '已登记，暂时保持停用');
        } catch (error) {
          say(status, error.message || '没有登记成功', true);
          save.disabled = false;
          save.textContent = '登记';
        }
      });
      cancel.addEventListener('click', () => { draftOpen = false; render(); });
      return el('div', { className: 'route-card resident-card is-draft' }, [
        el('div', { className: 'route-head' }, [el('div', { className: 'route-title', text: '新居民' })]),
        el('div', { className: 'settings-grid' }, [
          field('名字', name),
          routeField(route, routeStatus, '只列出可用于居民聊天的安全隔离线路'),
          field('人格设定', persona, { full: true }),
        ]),
        el('p', { className: 'hint', text: '登记后先是停用状态；头像在登记后可以换。' }),
        el('div', { className: 'section-actions' }, [save, cancel]),
        status,
      ]);
    }

    function avatarTools(row, image, status) {
      const file = el('input', { type: 'file', accept: 'image/png,image/jpeg,image/webp,image/gif', hidden: true });
      const pick = el('button', { type: 'button', className: 'ghost-btn', text: '换头像' });
      const reset = el('button', { type: 'button', className: 'ghost-btn', text: '用名字首字', hidden: !row.avatar_url });
      pick.addEventListener('click', () => file.click());
      file.addEventListener('change', async () => {
        const chosen = file.files?.[0];
        file.value = '';
        if (!chosen) return;
        pick.disabled = true;
        pick.textContent = '上传中…';
        try {
          await avatarRequest(row.id, 'POST', chosen);
          await load();
          root.showToast?.('头像已更换，跟随当前皮肤保存');
        } catch (error) {
          say(status, error.message || '头像没有换成功', true);
          pick.disabled = false;
          pick.textContent = '换头像';
        }
      });
      reset.addEventListener('click', async () => {
        reset.disabled = true;
        try {
          await avatarRequest(row.id, 'DELETE');
          await load();
        } catch (error) {
          say(status, error.message || '没有恢复成功', true);
          reset.disabled = false;
        }
      });
      return el('div', { className: 'resident-inline-actions' }, [image, pick, reset, file]);
    }

    async function avatarRequest(id, method, chosen) {
      const active = await request('GET', '/api/themes/active');
      const url = `/api/themes/${encodeURIComponent(active.id)}/slots/avatars/${encodeURIComponent(id)}`;
      const options = { method };
      if (chosen) {
        options.body = new FormData();
        options.body.append('file', chosen);
      }
      const response = await fetch(url, options);
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(payload.detail || `请求失败 (${response.status})`);
      return payload;
    }

    function residentCard(row) {
      const open = expanded.has(row.id);
      const avatarSrc = row.avatar_url || initialAvatar(row.id, row.name);
      const toggle = el('button', {
        type: 'button', className: `ghost-btn route-icon-btn route-toggle${open ? ' is-open' : ''}`,
        'aria-label': open ? `收起${row.name}` : `展开${row.name}`, 'aria-expanded': open ? 'true' : 'false',
      }, [el('span', { text: '›' })]);
      const head = el('div', { className: 'route-head resident-head' }, [
        el('div', { className: 'resident-head-main' }, [
          el('img', { className: 'resident-avatar', src: avatarSrc, alt: '' }),
          el('div', { className: 'resident-head-text' }, [
            el('div', { className: 'route-title', text: row.name }),
            el('div', { className: `resident-status${row.active && !row.route_status.ok ? ' is-error' : ''}`, text: statusLine(row) }),
          ]),
        ]),
        el('div', { className: 'route-actions' }, [toggle]),
      ]);
      const card = el('div', { className: `route-card resident-card${row.active ? '' : ' is-away'}`, dataset: { residentId: row.id } }, [head]);
      head.addEventListener('click', () => {
        if (expanded.has(row.id)) expanded.delete(row.id); else expanded.add(row.id);
        render();
      });
      if (!open) return card;

      const name = nameInput(row.name);
      const persona = personaInput(row.persona);
      const route = routeSelect(row.route);
      const routeStatus = el('p', { className: 'hint', role: 'status' });
      const status = el('p', { className: 'hint', role: 'status' });
      const save = el('button', { type: 'button', className: 'btn-save', text: '保存' });
      const flip = el('button', { type: 'button', className: 'btn-cancel', text: row.active ? '停用' : '入住' });
      const blocked = !row.active && !data.admission_open;
      if (blocked) flip.disabled = true;

      async function submit(changes, button, busyText, doneText) {
        const label = button.textContent;
        button.disabled = true;
        button.textContent = busyText;
        say(status, '');
        try {
          await request('PATCH', `${BASE}/${encodeURIComponent(row.id)}`, { revision: row.revision, ...changes });
          await load();
          root.showToast?.(doneText);
        } catch (error) {
          say(status, error.message || '没有保存成功', true);
          button.disabled = false;
          button.textContent = label;
        }
      }

      save.addEventListener('click', () => {
        const changes = {};
        if (name.value.trim() !== row.name) changes.name = name.value;
        if (persona.value.trim() !== row.persona) changes.persona = persona.value;
        if (route.value !== row.route) changes.route = route.value;
        if (!Object.keys(changes).length) { say(status, '没有改动'); return; }
        submit(changes, save, '保存中…', '已保存，下一句话起生效');
      });
      flip.addEventListener('click', () => {
        if (row.active) submit({ active: false }, flip, '停用中…', `${row.name} 已停用，记录都留着`);
        else submit({ active: true }, flip, '入住中…', `${row.name} 入住了`);
      });

      const avatar = el('img', { className: 'resident-avatar is-large', src: avatarSrc, alt: `${row.name}的头像` });
      card.appendChild(el('div', { className: 'route-body' }, [
        el('div', { className: 'settings-grid' }, [
          field('名字', name),
          el('div', { className: 'field' }, [el('span', { className: 'form-label', text: '头像' }), avatarTools(row, avatar, status)]),
          routeField(route, routeStatus, '只列出可用于居民聊天的安全隔离线路；线路不可用时这位居民会直接提示失败，不会换用别的线路'),
          field('人格设定', persona, { full: true }),
        ]),
        el('p', { className: 'hint', text: row.active
          ? '停用后不再在群聊里发言，也不能开新的私聊；正在说的那句会作废。聊天记录、记忆和群聊成员身份都留着，随时可以重新入住。'
          : (blocked ? '已暂停入住，仍可修改资料和线路。' : '入住后会出现在聊天室的“+ 私聊”里，原来的记录和记忆都还在。') }),
        el('div', { className: 'section-actions' }, [save, flip]),
        status,
      ]));
      return card;
    }

    function render() {
      list.replaceChildren();
      if (!data) return;
      if (draftOpen) list.appendChild(draftCard());
      for (const row of data.residents) list.appendChild(residentCard(row));
      if (!draftOpen && !data.residents.length) {
        list.appendChild(el('div', { className: 'empty-route', text: '还没有新居民。点下面的“新增居民”登记第一位。' }));
      }
      notice.hidden = false;
      notice.textContent = data.admission_open
        ? '紧急归巢只支持岚和 Lumi。有新居民的房间或记忆时，归巢会整包停止；有新居民的房间也不能按月归档。请使用完整备份。'
        : '已暂停入住，可以先登记和配置。';
      addButton.hidden = draftOpen;
    }

    function load() {
      if (loading) return loading;
      loading = request('GET', BASE).then(payload => {
        data = payload;
        render();
      }).catch(error => {
        data = null;
        list.replaceChildren(el('div', { className: 'empty-route', text: error.message || '读取居民失败，请刷新设置页再试。' }));
      }).finally(() => { loading = null; });
      return loading;
    }

    addButton.addEventListener('click', () => {
      if (!data) return;
      draftOpen = true;
      render();
      list.querySelector('.is-draft input')?.focus();
    });
    panel.addEventListener('toggle', () => { if (panel.open) load(); });
    if (panel.open) load();

    return { refresh: load };
  }

  root.AionResidentAdminSettings = { mount, initialAvatar };
})(globalThis);
