/* 首页未读按会话保存，提示音只响应实时到达的消息。 */
((root) => {
  const prefix = 'aion_incoming_v1:';
  const baselineKey = prefix + 'baseline';
  const sharedSoundKey = prefix + 'sound';
  const playedKey = prefix + 'played';
  const sounds = {
    glass: { label: '小玻璃瓶碎', url: '/public/message-vial-shatter.wav' },
    ceramic: { label: '瓷杯轻碰', url: '/public/message-ceramic-tink.wav' },
    standard: { label: '默认提示音', url: '/public/收到消息.mp3' },
    bell: { label: '长铃音', url: '/public/ringbell1.mp3' },
    off: { label: '静音', url: '' },
  };
  const recommended = { chat: 'glass', chatroom: 'ceramic', lumi: 'ceramic' };
  const nativeApp = /AionChatApp/.test(root.navigator.userAgent);
  const listeners = new Set();
  const fallbackStore = new Map();
  const playing = new Set();
  const players = new Map();
  let latest = [];
  let earliestLive = Infinity;
  let refreshPromise;
  let refreshTimer;

  function read(key) {
    try { return fallbackStore.has(key) ? fallbackStore.get(key) : JSON.parse(root.localStorage.getItem(key)); }
    catch (_) { return fallbackStore.get(key); }
  }

  function write(key, value) {
    try {
      root.localStorage.setItem(key, JSON.stringify(value));
      fallbackStore.delete(key);
    } catch (_) { fallbackStore.set(key, value); }
  }

  function cursor(message) {
    if (typeof message?.id !== 'string' || !message.id || !Number.isFinite(message.created_at)) return null;
    return [message.created_at, message.id];
  }

  function newer(a, b) {
    return a && (!b || a[0] > b[0] || (a[0] === b[0] && a[1] > b[1]));
  }

  function isIncoming(kind, message) {
    if (kind === 'lumi' || kind === 'chatroom') {
      if (message?.sender === 'system' && /^cm_due_\d+$/.test(message.id)) return true;
    }
    return kind === 'chat' ? message?.role === 'assistant'
      : (kind === 'chatroom' || kind === 'lumi') && !!message?.sender && !['user', 'system'].includes(message.sender);
  }

  // 同一批窗口搬家，不重置原来的已读位置。
  function readKey(kind, scope) { return `${prefix}read:${kind === 'lumi' ? 'chatroom' : kind}:${scope}`; }

  function publish() {
    if (!listeners.size) return;
    const badges = { chat: false, chatroom: false, lumi: false };
    const baseline = read(baselineKey);
    for (const item of latest) {
      if (!Object.hasOwn(badges, item.kind)) continue;
      if (item.created_at >= baseline && newer(cursor(item), read(readKey(item.kind, item.scope_id)))) {
        badges[item.kind] = true;
      }
    }
    listeners.forEach(listener => listener(badges));
  }

  function refresh() {
    if (refreshPromise) return refreshPromise;
    refreshPromise = (async () => {
      const response = await root.fetch('/api/message-notifications/latest', { cache: 'no-store' });
      if (!response.ok) return;
      const data = await response.json();
      if (!Array.isArray(data.latest) || !Number.isFinite(data.as_of)) return;
      if (read(baselineKey) == null) write(baselineKey, Math.min(earliestLive, data.as_of));
      latest = data.latest;
      publish();
    })().catch(() => {}).finally(() => { refreshPromise = null; });
    return refreshPromise;
  }

  function queueRefresh() {
    if (refreshTimer) return;
    refreshTimer = root.setTimeout(async () => {
      if (refreshPromise) await refreshPromise;
      refreshTimer = null;
      refresh();
    }, 80);
  }

  function markRead(kind, scope, messages) {
    const key = readKey(kind, scope);
    const previous = read(key);
    let through = previous;
    for (const message of messages) {
      if (!isIncoming(kind, message)) continue;
      const point = cursor(message);
      if (newer(point, through)) through = point;
    }
    if (through !== previous) {
      write(key, through);
      publish();
    }
  }

  function pageVisible() {
    return !root.document.hidden && root.frameElement?.dataset?.aionSubPageVisible !== '0';
  }

  function watchConversation(kind, container, getConversation) {
    if (!container) return;
    let pending = false;
    // Android 会主动转发前后台状态，避免后台 WebView 误把消息读掉。
    let foreground = !nativeApp;
    const trigger = () => {
      if (pending) return;
      pending = true;
      root.requestAnimationFrame(() => {
        pending = false;
        if (!foreground || !pageVisible() || !container.clientHeight
            || container.scrollHeight - container.scrollTop - container.clientHeight > 48) return;
        const view = getConversation();
        if (!view?.id) return;
        const rendered = new Set(Array.from(container.querySelectorAll('[data-msg-id]'), row => row.dataset.msgId));
        markRead(view.kind || kind, view.id, view.messages.filter(message => rendered.has(message.id)));
      });
    };
    const previousForeground = root.onAionAppForegroundChanged;
    root.onAionAppForegroundChanged = active => {
      previousForeground?.(active);
      foreground = !!active;
      trigger();
    };
    const previousVisibility = root.onAionSubPageVisibilityChanged;
    root.onAionSubPageVisibilityChanged = visible => {
      previousVisibility?.(visible);
      if (visible) trigger();
    };
    new root.MutationObserver(trigger).observe(container, { childList: true });
    container.addEventListener('scroll', trigger, { passive: true });
    root.document.addEventListener('visibilitychange', trigger);
    ['focus', 'pageshow'].forEach(event => root.addEventListener(event, trigger));
    trigger();
    return trigger;
  }

  function soundKey(kind) { return `${sharedSoundKey}:${kind}`; }

  function getSound(kind) {
    if (!Object.hasOwn(recommended, kind)) return 'off';
    const value = read(soundKey(kind));
    if (Object.hasOwn(sounds, value)) return value;
    if (kind === 'lumi') {
      const original = getSound('chatroom');
      write(soundKey('lumi'), original);
      return original;
    }
    // 用户在旧版全局静音时，拆分设置也不自行恢复响铃。
    return read(sharedSoundKey) === 'off' ? 'off' : recommended[kind];
  }

  function setSound(kind, value) {
    if (kind === 'chatroom') getSound('lumi');
    if (Object.hasOwn(recommended, kind) && Object.hasOwn(sounds, value)) write(soundKey(kind), value);
  }

  async function playSound(choice, slot) {
    if (!Object.hasOwn(sounds, choice) || !sounds[choice].url) return false;
    try {
      let player = players.get(slot);
      if (player?.choice !== choice) {
        player?.audio.pause();
        player = { choice, audio: new root.Audio(sounds[choice].url) };
        players.set(slot, player);
      }
      player.audio.currentTime = 0;
      await player.audio.play();
      return true;
    } catch (_) { return false; }
  }

  function ring(kind, id) {
    const key = `${kind}:${id}`;
    // 安卓由现有系统通知频道负责响铃；嵌入的首页/聊天室也不和外层聊天页抢响。
    if (nativeApp || root.parent !== root || getSound(kind) === 'off' || playing.has(key)) return;
    playing.add(key);
    const playOnce = async () => {
      const recent = read(playedKey) || [];
      if (recent.includes(key)) return;
      if (await playSound(getSound(kind), kind)) write(playedKey, [...(read(playedKey) || []), key].slice(-80));
    };
    const work = root.navigator.locks
      ? root.navigator.locks.request(prefix + key, playOnce) : playOnce();
    void work.catch(() => {}).finally(() => playing.delete(key));
  }

  function roomVisible(scope) {
    if (!pageVisible()) return false;
    if (root.crGetCurrentRoom?.()?.id === scope) return true;
    const frames = root.document?.querySelectorAll?.('iframe') || [];
    for (const frame of frames) {
      if (frame.dataset?.aionSubPageVisible === '0' || frame.offsetWidth === 0) continue;
      if (frame.dataset?.aionSubPageVisible !== '1' && !frame.offsetWidth) continue;
      try {
        const win = frame.contentWindow;
        if (win && !win.document?.hidden && win.crGetCurrentRoom?.()?.id === scope) return true;
      } catch (_) {}
    }
    return false;
  }

  function onLiveEvent(event) {
    if (event?.sync_event) return;
    if (['msg_deleted', 'chatroom_msg_deleted', 'conv_deleted', 'chatroom_room_deleted'].includes(event?.type)) {
      if (listeners.size) queueRefresh();
      return;
    }
    const message = event?.data;
    const due = message?.sender === 'system' && /^cm_due_\d+$/.test(message.id);
    const kind = event?.type === 'msg_created' ? 'chat'
      : event?.type === 'chatroom_msg_created' ? (due || message?.room_type === 'connor_1v1' ? 'lumi' : 'chatroom') : null;
    const scope = kind === 'chat' ? message?.conv_id : message?.room_id;
    if (!kind || !scope || !isIncoming(kind, message) || !cursor(message)) return;
    if (read(baselineKey) == null) earliestLive = Math.min(earliestLive, message.created_at);
    if (listeners.size || read(baselineKey) == null) queueRefresh();
    if (due && roomVisible(scope)) return;
    ring(kind, message.id);
  }

  function watchHome(listener) {
    listeners.add(listener);
    refresh();
    root.setInterval(() => { if (pageVisible()) refresh(); }, 30000);
    ['focus', 'pageshow'].forEach(event => root.addEventListener(event, () => { if (pageVisible()) refresh(); }));
    root.document.addEventListener('visibilitychange', () => { if (pageVisible()) refresh(); });
    root.addEventListener('storage', event => {
      if (event.key === null || event.key.startsWith(prefix + 'read:') || event.key === baselineKey) publish();
    });
  }

  function mountSoundSettings(section) {
    if (!section) return;
    section.hidden = false;
    if (nativeApp) {
      section.querySelector('#androidMessageSoundHint').hidden = false;
      return;
    }
    section.querySelector('#browserMessageSoundControls').hidden = false;
    for (const row of section.querySelectorAll('[data-message-sound]')) {
      const kind = row.dataset.messageSound;
      const choice = row.querySelector('select');
      const preview = row.querySelector('button');
      const status = row.querySelector('[role="status"]');
      for (const [value, sound] of Object.entries(sounds)) {
        choice.add(new root.Option(sound.label, value));
      }
      const sync = () => {
        choice.value = getSound(kind);
        preview.disabled = choice.value === 'off';
      };
      sync();
      choice.addEventListener('change', () => {
        setSound(kind, choice.value);
        sync();
        status.textContent = '已保存';
      });
      preview.addEventListener('click', async () => {
        status.textContent = (await playSound(choice.value, 'preview')) ? '' : '没能播放，请检查浏览器的声音权限。';
      });
      root.addEventListener('storage', event => {
        if (event.key === null || event.key === soundKey(kind) || event.key === sharedSoundKey) sync();
      });
    }
  }

  root.AionMessageNotifications = {
    onLiveEvent, refresh, watchHome, watchConversation, getSound, setSound, mountSoundSettings,
    initBaseline: () => { if (read(baselineKey) == null) refresh(); },
  };
})(window);
