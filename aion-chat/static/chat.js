let conversations = [];
let currentConvId = null;
let currentMessages = [];
let privateMessageRevision = 0;
let serverMessageIds = new Set();
let models = [];
let privateModelReady = Promise.resolve();
const DEPRECATED_MODEL_PROVIDERS = new Set(["gemini_cli"]);
let sending = false;
let streamingAiId = null;
let privateTypingStatus = null;
let _abortController = null;  // 用于中止 AI 生成
let camCheckMsgId = null;
let poiSearchMsgId = null;
let poiSearchCategories = null;
let chatroomConfig = {};
let proactiveCompanionshipStatus = { aion: false, connor: false };

function applyProactiveCompanionshipStatus(data) {
  for (const role of (data?.roles || [])) {
    proactiveCompanionshipStatus[role.actor] = !!role.active;
  }
  window.ProactiveOrbit?.applyStatus(proactiveCompanionshipStatus, ['aion']);
}

async function loadProactiveCompanionshipStatus() {
  try {
    const res = await fetch('/api/proactive-companionship', { cache: 'no-store' });
    if (res.ok) applyProactiveCompanionshipStatus(await res.json());
  } catch (_) {}
}

// 客户端唯一 ID（持久化）— 不用 crypto.randomUUID() 因为 WebView 非安全上下文不支持
const _clientId = localStorage.getItem('aion_client_id') || (() => {
  const a = new Uint8Array(16); crypto.getRandomValues(a);
  a[6] = (a[6] & 0x0f) | 0x40; a[8] = (a[8] & 0x3f) | 0x80;
  const h = [...a].map(b => b.toString(16).padStart(2, '0')).join('');
  const id = `${h.slice(0,8)}-${h.slice(8,12)}-${h.slice(12,16)}-${h.slice(16,20)}-${h.slice(20)}`;
  localStorage.setItem('aion_client_id', id); return id;
})();
let ws = null;
const _securityAlertUi = import('/static/security-alert.js?v=20260813-482d7f')
  .then(() => globalThis.AionSecurityAlerts?.init())
  .then(() => globalThis.AionSecurityAlerts)
  .catch(() => null);
let pendingAttachments = [];  // [{url, type, name}]
let worldBook = { ai_persona: "", user_persona: "", ai_name: "AI", user_name: "你" };
let msgDebugData = {};  // { msgId: { model, recalled_memories, prompt_messages, prompt_count, usage } }
let systemLogs = [];    // 服务端持久保留最近 100 条 AI 调用
let msgMusicCards = {}; // { msgId: [{ id, name, artist, album, cover, audio_url, candidates }] }
let hasMoreMessages = false;   // 是否还有更早的消息可加载
let loadingMore = false;       // 防止重复加载
let _suppressScrollBottom = false; // 星标跳转时抑制自动滚底
const MSG_PAGE_SIZE = 50;
const PRIVATE_SYNC_SEQ_KEY = 'aion_sync_seq_v1:chat';
let privateSyncReplayPromise = null;
let privateConversationLoadId = 0;
const $ = id => document.getElementById(id);

window.addEventListener('aion-client-update-ready', () => {
  if (window.__aionClientUpdateScheduled) return;
  window.__aionClientUpdateScheduled = true;
  const reloadWhenIdle = () => {
    let active = document.activeElement;
    let framedBusy = false;
    while (active?.tagName === 'IFRAME') {
      try {
        const child = active.contentWindow;
        framedBusy = framedBusy || !!child?.isAionClientUpdateBusy?.();
        active = child?.document.activeElement;
      } catch (_) { framedBusy = true; break; }
    }
    const editing = active?.matches?.('input,textarea,select,[contenteditable="true"]');
    if (sending || streamingAiId || editing || framedBusy || voiceInCall
        || (typeof videoCall !== 'undefined' && videoCall.active)) {
      setTimeout(reloadWhenIdle, 1500);
      return;
    }
    location.reload();
  };
  setTimeout(reloadWhenIdle, 800);
});

// ── 收发消息音效 ──
const sndSend = new Audio('/public/发送消息.mp3');
sndSend.preload = 'auto';
// 在首次用户交互时解锁音频（部分浏览器/WebView 要求）
let _audioUnlocked = false;
function _unlockAudio() {
  if (_audioUnlocked) return;
  _audioUnlocked = true;
  sndSend.load();
  // 播放静音片段解锁
  sndSend.volume = 0; sndSend.play().then(() => { sndSend.pause(); sndSend.currentTime = 0; sndSend.volume = 1; }).catch(() => { sndSend.volume = 1; });
  document.removeEventListener('click', _unlockAudio);
  document.removeEventListener('touchstart', _unlockAudio);
}
document.addEventListener('click', _unlockAudio);
document.addEventListener('touchstart', _unlockAudio);
function playSend() { sndSend.currentTime = 0; sndSend.play().catch(() => {}); }

function applyAionTheme(theme) {
  const next = theme === 'light' ? 'light' : 'dark';
  document.documentElement.dataset.theme = next;
  document.body.dataset.theme = next;
  localStorage.setItem('aion_chat_theme', next);
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute('content', next === 'dark' ? '#050923' : '#f5e5e4');
  // 通知原生 App 切换状态栏图标颜色
  if (window.AionStatusBar) window.AionStatusBar.setBarStyle(next);
  if ($('subPageOverlay')?.classList.contains('show')) scheduleSubPageChromeSync();
}

function toggleAionTheme() {
  applyAionTheme(document.body.dataset.theme === 'light' ? 'dark' : 'light');
}

applyAionTheme(localStorage.getItem('aion_chat_theme') || 'dark');
window.addEventListener('storage', e => {
  if (e.key === 'aion_chat_theme') applyAionTheme(e.newValue || 'dark');
});

// ── 初始化 ──
// 记忆库「查看原文」会带上 ?conv=&msg=；只用这一次，随即从地址栏去掉，
// 以免之后每次打开主聊天都再次跳回那条原文。
function consumeLaunchQueryParams(keys) {
  const url = new URL(location.href);
  const consumed = {};
  let changed = false;
  for (const key of keys) {
    consumed[key] = url.searchParams.get(key);
    if (url.searchParams.has(key)) {
      url.searchParams.delete(key);
      changed = true;
    }
  }
  if (changed) {
    const qs = url.searchParams.toString();
    history.replaceState(history.state, '', url.pathname + (qs ? '?' + qs : '') + url.hash);
  }
  return consumed;
}

async function init() {
  const modelReady = privateModelReady = api("GET", "/api/models").then(result => {
    models = result;
    const selected = conversations.find(c => c.id === currentConvId)?.model || $("modelSelect").value;
    renderModelSelect();
    if (selected) $("modelSelect").value = selected;
    renderModelEffort();
  }).catch(e => console.warn('加载模型列表失败:', e));
  const settings = api("GET", "/api/worldbook").then(result => { worldBook = result || {}; });
  const conversationList = api("GET", "/api/conversations");
  api("GET", "/api/chatroom/config")
    .then(config => { chatroomConfig = config; })
    .catch(() => { chatroomConfig = {}; });
  loadProactiveCompanionshipStatus();
  if (window.AionOfflineChat?.supported?.()) {
    // 手机可读本机聊天时，不能让非必需的世界书请求挡住首屏。
    settings.catch(error => console.warn('暂未加载聊天显示设置:', error));
    conversations = await conversationList;
  } else {
    [, conversations] = await Promise.all([settings, conversationList]);
  }
  // 先恢复上下文条数设置，避免首屏选择会话时先按默认值 30 请求目录
  const savedCtx = localStorage.getItem('aion_context_limit');
  if (savedCtx && $("contextSlider")) {
    $("contextSlider").value = savedCtx;
    if ($("contextValue")) $("contextValue").textContent = savedCtx + '条';
  }
  const { conv: targetConvId, msg: targetMsgId } = consumeLaunchQueryParams(['conv', 'msg']);
  const lastId = localStorage.getItem('aion_last_conv');
  if (currentConvId) {
    // The desktop is already interactive; keep a conversation opened by the
    // user while these bootstrap requests were running.
    renderConvList();
  } else if (targetConvId && conversations.find(c => c.id === targetConvId)) {
    await selectConv(targetConvId);
    if (targetMsgId) setTimeout(() => jumpToChatMessage(targetConvId, targetMsgId), 100);
  } else if (lastId && conversations.find(c => c.id === lastId)) {
    await selectConv(lastId);
  } else if (window.AionOfflineChat?.isOffline?.()) {
    if (conversations.length) await selectConv(conversations[0].id);
    else {
      renderConvList();
      $("messages").textContent = '这台手机还没有保存的私聊。联网打开会话后，下次可在这里查看。';
    }
  } else if (conversations.length === 0) {
    await modelReady; // A brand-new conversation still needs its initial model.
    await newConversation();
  } else {
    renderConvList();
    renderMessages();
  }
  // 恢复温度设置
  const savedTemp = localStorage.getItem('aion_temperature');
  renderModelEffort();
  const savedCodexVerbosity = localStorage.getItem('aion_codex_verbosity');
  const verbositySelect = document.getElementById('codexVerbositySelect');
  if (verbositySelect) {
    verbositySelect.value = ['low', 'medium', 'high'].includes(savedCodexVerbosity) ? savedCodexVerbosity : 'high';
  }
  if (typeof refreshCodexVerbosityFromServer === 'function') refreshCodexVerbosityFromServer();
  if (savedTemp) { $("tempSlider").value = savedTemp; $("tempValue").textContent = savedTemp; }
  // 恢复最大回复长度设置
  const savedMaxTokens = localStorage.getItem('aion_max_tokens');
  if (savedMaxTokens) { $("maxTokensSlider").value = savedMaxTokens; const v = parseInt(savedMaxTokens); $("maxTokensValue").textContent = v === 0 ? '不限' : v; }
  connectWS();
  // 滚动到顶部自动加载更早消息，历史切片滑到底部自动加载更新消息
  $("messages").addEventListener("scroll", function() {
    if (typeof privateHistoryPager !== 'undefined') {
      privateHistoryPager.handleScroll();
      return;
    }
    if (this.scrollTop < 80) loadOlderMessages();
  });
  // 请求系统通知权限
  if ('Notification' in window && Notification.permission === 'default') {
    Notification.requestPermission();
  }
  window.consumeForwardedMemoryDraft?.();
}

window.consumeForwardedMemoryDraft = function() {
  try {
    const raw = localStorage.getItem('aion_memory_forward_draft');
    if (!raw) return false;
    const parsed = JSON.parse(raw);
    if (!parsed || parsed.target !== 'chat' || !parsed.text) return false;
    if (parsed.created_at && Date.now() - Number(parsed.created_at) > 600000) {
      localStorage.removeItem('aion_memory_forward_draft');
      return false;
    }
    const inputEl = $('input');
    if (!inputEl) return false;
    localStorage.removeItem('aion_memory_forward_draft');
    inputEl.value = inputEl.value.trim() ? `${inputEl.value.replace(/\s+$/, '')}\n\n${parsed.text}` : String(parsed.text);
    if (typeof autoResize === 'function') autoResize(inputEl);
    inputEl.focus();
    inputEl.setSelectionRange?.(inputEl.value.length, inputEl.value.length);
    return true;
  } catch (e) {
    return false;
  }
};
window.addEventListener('focus', () => window.consumeForwardedMemoryDraft?.());

function escHtml(s) { const d = document.createElement("div"); d.textContent = s; return d.innerHTML; }
function renderInnerMonologues(html) {
  return String(html || '').replace(/[\[【]心里嘀咕[：:]\s*([^\]】]+?)[\]】]/g, (_, content) =>
    `<span class="inner-monologue">${content.trim()}</span>`
  );
}
function innerMonologueText(s) {
  const match = String(s || '').match(/^\s*[\[【]心里嘀咕[：:]\s*([^\]】]+?)[\]】]\s*$/);
  return match ? match[1].trim() : null;
}
function splitInnerMonologueParts(s) {
  const items = [];
  const text = String(s || '');
  const monologueRe = /[\[【]心里嘀咕[：:]\s*([^\]】]+?)[\]】]/g;
  let last = 0;
  let match;
  while ((match = monologueRe.exec(text)) !== null) {
    const before = text.slice(last, match.index).trim();
    if (before) items.push({ type: 'bubble', text: before });
    const thought = (match[1] || '').trim();
    if (thought) items.push({ type: 'monologue', text: thought });
    last = monologueRe.lastIndex;
  }
  const tail = text.slice(last).trim();
  if (tail) items.push({ type: 'bubble', text: tail });
  return items;
}
function hasInnerMonologue(s) {
  return /[\[【]心里嘀咕[：:]\s*[^\]】]+?[\]】]/.test(String(s || ''));
}
function renderMsgPart(p) {
  return splitInnerMonologueParts(p).map(item => {
    if (item.type === 'monologue') return `<div class="inner-monologue-line">${escHtml(item.text)}</div>`;
    return `<div class="msg-bubble">${formatMsg(item.text)}</div>`;
  }).join('');
}
function renderBandVibrationNote(atts) {
  const note = (Array.isArray(atts) ? atts : []).find(item =>
    item && typeof item === 'object' && item.type === 'band_vibration'
  );
  if (!note) return '';
  const fallback = note.note
    ? `${note.pattern === 'call' ? '手环呼唤：' : '手环轻震：'}${note.note}`
    : (note.pattern === 'call'
      ? '手环震动：紧急呼叫！'
      : '手环震动：轻轻想了你一下');
  return `<div class="band-vibration-line">${escHtml(note.label || fallback)}</div>`;
}
function formatMsg(s) {
  // 先转义 HTML，再将 [[image:path]] 标记渲染为 <img>
  const escaped = escHtml(s);
  // 渲染 [转账给XXX：N元] 或 [转账：N元] 为微信风格卡片
  const transferRe = /\[\u8f6c\u8d26(?:\u7ed9([^\uff1a:]+?))?[\uff1a:]\s*(-?\d+(?:\.\d+)?)\s*\u5143\]/g;
  const aiName = (worldBook && worldBook.ai_name) || 'AI';
  const userName = (worldBook && worldBook.user_name) || '你';
  let processed = escaped.replace(transferRe, (match, recipient, amount) => {
    const val = parseFloat(amount);
    const isNeg = val < 0;
    const absVal = Math.abs(val);
    const targetName = recipient ? recipient.trim() : '';
    if (isNeg) {
      // 负数 = 钱包扣除
      return `<div class="transfer-card deduct"><div class="transfer-card-icon-wrap"><svg viewBox="0 0 40 40" width="28" height="28"><circle cx="20" cy="20" r="18" fill="none" stroke="#fff" stroke-width="2.5"/><line x1="14" y1="14" x2="26" y2="26" stroke="#fff" stroke-width="2.5" stroke-linecap="round"/><line x1="26" y1="14" x2="14" y2="26" stroke="#fff" stroke-width="2.5" stroke-linecap="round"/></svg></div><div class="transfer-card-body"><div class="transfer-card-amount">¥${absVal}</div><div class="transfer-card-desc">钱包扣除${targetName ? '（' + targetName + '）' : ''}</div></div><div class="transfer-card-footer">扣除</div></div>`;
    } else {
      // 正数 = 转账
      const descText = targetName ? `转账给${targetName}` : '发起了一笔转账';
      return `<div class="transfer-card"><div class="transfer-card-icon-wrap"><svg viewBox="0 0 40 40" width="28" height="28"><circle cx="20" cy="20" r="18" fill="none" stroke="#fff" stroke-width="2.5"/><path d="M12 17h12M24 17l-3-3" stroke="#fff" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" fill="none"/><path d="M28 23H16M16 23l3 3" stroke="#fff" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" fill="none"/></svg></div><div class="transfer-card-body"><div class="transfer-card-amount">¥${absVal}</div><div class="transfer-card-desc">${descText}</div></div><div class="transfer-card-footer">转账</div></div>`;
    }
  });
  // 渲染 [[image:path]]
  const imgRe = /\[\[image:(\S+?)\]\]/g;
  let result = '', lastIdx = 0, match;
  while ((match = imgRe.exec(processed)) !== null) {
    result += processed.slice(lastIdx, match.index).replace(/\n/g, '<br>');
    const safeUrl = match[1];
    result += `<img class="cr-inline-img" ${ChatImagePreview.attributes(safeUrl, true)} ${imageInteractionAttrs()}>`;
    lastIdx = imgRe.lastIndex;
  }
  result += processed.slice(lastIdx).replace(/\n/g, '<br>');
  return renderInnerMonologues(result);
}

// ── 配置弹窗 ──
function toggleConfig(e) {
  e.stopPropagation();
  $("configPopup").classList.toggle("show");
  if ($('configPopup').classList.contains('show')) {
    refreshTTSVoices();
    refreshCodexVerbosityFromServer();
    if (currentConvId) syncPrivateIntimacy(currentConvId);
  }
}
document.addEventListener("click", e => {
  const p = $("configPopup");
  if (p.classList.contains("show") && !p.contains(e.target)) p.classList.remove("show");
});

const INTIMACY_PRIVATE_KEY_PREFIX = 'aionshome_intimacy_private_v1:';

function privateIntimacyStorageKey(convId) {
  return INTIMACY_PRIVATE_KEY_PREFIX + String(convId || '');
}

function privateIntimacyEnabled(convId) {
  return !!convId && localStorage.getItem(privateIntimacyStorageKey(convId)) === '1';
}

function applyPrivateIntimacyState(data = {}) {
  const toggle = $('intimacySkillToggle');
  const status = $('intimacySkillStatus');
  const startBtn = $('intimacyStartBtn');
  const previewBtn = $('intimacyPreviewBtn');
  const enabled = !!data.enabled;
  const state = data.state || (enabled ? 'armed' : 'off');
  if (toggle) toggle.checked = enabled;
  if (status) {
    const seen = new Set(Array.isArray(data.seen_actors) ? data.seen_actors : []);
    const receipt = state === 'active' ? (seen.has('aion') ? ' · 已读取' : ' · 等待读取') : '';
    status.textContent = (state === 'active' ? '进行中' : (state === 'armed' ? '待机' : '关闭')) + receipt;
  }
  if (startBtn) {
    startBtn.style.display = enabled ? 'block' : 'none';
    startBtn.textContent = state === 'active' ? '换一套玩法' : '开始本轮';
    startBtn.disabled = false;
  }
  if (previewBtn) previewBtn.disabled = state !== 'active';
}

async function syncPrivateIntimacy(convId) {
  if (!convId) return;
  const enabled = privateIntimacyEnabled(convId);
  try {
    const state = await api('GET', '/api/conversations/' + encodeURIComponent(convId) + '/intimacy');
    if (convId === currentConvId) applyPrivateIntimacyState(state);
  } catch (e) {
    applyPrivateIntimacyState({ enabled, state: enabled ? 'armed' : 'off' });
    console.warn('[intimacy] private sync failed:', e);
  }
}

async function toggleIntimacySkill() {
  if (!currentConvId) return;
  const enabled = !!$('intimacySkillToggle')?.checked;
  localStorage.setItem(privateIntimacyStorageKey(currentConvId), enabled ? '1' : '0');
  try {
    const state = await api('PUT', '/api/conversations/' + encodeURIComponent(currentConvId) + '/intimacy', { enabled });
    applyPrivateIntimacyState(state);
  } catch (e) {
    applyPrivateIntimacyState({ enabled, state: enabled ? 'armed' : 'off' });
    console.warn('[intimacy] private toggle failed:', e);
  }
}

async function startIntimacyRound() {
  if (!currentConvId || !$('intimacySkillToggle')?.checked) return;
  const btn = $('intimacyStartBtn');
  if (btn) btn.disabled = true;
  try {
    const state = await api('POST', '/api/conversations/' + encodeURIComponent(currentConvId) + '/intimacy/start', {});
    applyPrivateIntimacyState(state);
  } catch (e) {
    if (btn) btn.disabled = false;
    console.warn('[intimacy] private start failed:', e);
  }
}

function renderIntimacyPreviewCard(container, card) {
  card = card || {};
  const lines = [];
  const add = (label, value) => {
    const text = Array.isArray(value) ? value.filter(Boolean).join('、') : String(value || '').trim();
    if (text) lines.push(`${label}：${text}`);
  };
  lines.push('核心');
  add('主类', card.category);
  add('子玩法', card.subtypes);
  lines.push('', '场景与姿势');
  add('地点', card.location);
  add('主位', card.position);
  add('换位', card.transition_position);
  lines.push('', '心理与辅助');
  add('暴露风险', card.exposure);
  add('束缚', card.restraint);
  add('道具', card.props);
  add('服装玩法', card.clothing_play);
  add('心理', card.psychology);
  add('三人结构', card.group_dynamic);
  add('射精玩法', card.ejaculation_play);
  lines.push('', '最终设定');
  if (card.mode === 'group') {
    add('男性位 A', card.final_finish?.a);
    add('男性位 B', card.final_finish?.b);
    add('关系', card.final_finish?.relation);
  } else {
    add('目标', card.final_finish?.target);
  }
  container.textContent = lines.join('\n').replace(/\n{3,}/g, '\n\n');
}

async function openIntimacyPreview() {
  if (!currentConvId) return;
  const modal = $('intimacyPreviewModal');
  const content = $('intimacyPreviewContent');
  const hint = $('intimacyPreviewHint');
  if (modal) modal.classList.add('show');
  if (content) content.textContent = '正在翻开本轮卡片…';
  if (hint) hint.textContent = '';
  try {
    const preview = await api('GET', '/api/conversations/' + encodeURIComponent(currentConvId) + '/intimacy/preview');
    if (content) {
      if (preview?.card) renderIntimacyPreviewCard(content, preview.card);
      else content.textContent = '当前还没有抽取玩法。';
    }
    if (hint) hint.textContent = preview?.reroll_queued ? '新玩法已排队，会在当前回复完成后生效。' : '';
  } catch (e) {
    if (content) content.textContent = '暂时无法读取本轮玩法。';
    console.warn('[intimacy] private preview failed:', e);
  }
}

function closeIntimacyPreview() {
  $('intimacyPreviewModal')?.classList.remove('show');
}

async function rerollIntimacyPreview() {
  if (!currentConvId) return;
  const btn = $('intimacyPreviewRerollBtn');
  if (btn) btn.disabled = true;
  try {
    const state = await api('POST', '/api/conversations/' + encodeURIComponent(currentConvId) + '/intimacy/start', {});
    applyPrivateIntimacyState(state);
    await openIntimacyPreview();
  } catch (e) {
    console.warn('[intimacy] private preview reroll failed:', e);
  } finally {
    if (btn) btn.disabled = false;
  }
}

// 同步温度到后端 settings

const CODEX_VERBOSITY_LEVELS = ["low", "medium", "high"];
let _codexVerbositySyncSeq = 0;

function normalizeCodexVerbosityValue(value) {
  const v = String(value || "").trim().toLowerCase();
  return CODEX_VERBOSITY_LEVELS.includes(v) ? v : "high";
}

function applyCodexVerbosityUi(value) {
  const el = document.getElementById("codexVerbositySelect");
  if (!el) return;
  el.value = normalizeCodexVerbosityValue(value);
}

async function refreshCodexVerbosityFromServer() {
  const seq = ++_codexVerbositySyncSeq;
  try {
    const s = await api("GET", "/api/settings");
    if (!s || seq !== _codexVerbositySyncSeq) return;
    const v = normalizeCodexVerbosityValue(s.codex_verbosity);
    localStorage.setItem("aion_codex_verbosity", v);
    applyCodexVerbosityUi(v);
  } catch (e) {
    // 保留本地缓存或默认值
  }
}

function renderModelEffort() {
  const el = document.getElementById('siwcEffortSelect');
  if (!el) return;
  const row = models.find(m => m.key === $("modelSelect").value);
  const native = row?.provider === '302.ai';
  $('fableCacheField').hidden = !row?.fable_cache;
  if (row?.fable_cache) $('fableCache').value = row.fable_cache;
  const conv = currentConvId && conversations.find(c => c.id === currentConvId);
  const cap = row?.effort_capability;
  if (cap && typeof window !== 'undefined' && window.AionEffortUI) {
    const explicitKey = native ? 'ai302_effort_explicit' : 'reasoning_effort_explicit';
    const hasExplicitField = !!(conv && Object.prototype.hasOwnProperty.call(conv, explicitKey));
    let targetVal = hasExplicitField
      ? conv[explicitKey]
      : (native
        ? (conv?.ai302_effort || row.ai302_effort || 'high')
        : (conv?.reasoning_effort || localStorage.getItem('aion_siwc_reasoning_effort') || ''));
    // 未单独配置窗口档位时，不把全局旧默认值误判成窗口不兼容，改展示“未设置（默认）”
    if (!hasExplicitField && !conv && cap.state === 'supported' && targetVal && !cap.supported_efforts?.includes(targetVal)) {
      targetVal = '';
    }
    window.AionEffortUI.renderSelect(el, cap, targetVal, {
      allowUnset: !!conv || !native,
      allowInherit: !!conv,
      unsetLabel: cap.default_effort ? `未设置（默认：${window.AionEffortUI.labelFor(cap.default_effort, cap)}）` : '未设置（上游默认）',
      hintEl: $('siwcEffortHint'),
    });
    return;
  }
  const maxOpt = el.querySelector('[value="max"]');
  if (maxOpt) maxOpt.hidden = !native;
  el.value = native ? conv?.ai302_effort || row?.ai302_effort || 'high' : conv?.reasoning_effort || localStorage.getItem('aion_siwc_reasoning_effort') || 'medium';
  if (!el.value || (!native && el.value === 'max')) el.value = 'medium';
}

async function syncSiwcEffort(el = document.getElementById("siwcEffortSelect")) {
  if (!el) return;
  const row = models.find(m => m.key === $("modelSelect").value);
  const hasCap = !!row?.effort_capability;
  const v = el.id === 'fableCache' ? (el.value || "5m") : (hasCap ? String(el.value || "") : (el.value || "medium"));
  const native = row?.provider === '302.ai';
  if (native && (el.id === 'fableCache' || !currentConvId)) {
    el.disabled = true;
    try {
      const key = el.id === 'fableCache' ? 'fable_cache' : 'ai302_effort';
      await api("PUT", "/api/settings", { [key]: v });
      row[key] = v;
    } catch (err) {
      showToast(err?.message || "模型选项保存失败");
    } finally {
      el.disabled = false;
      renderModelEffort();
    }
    return;
  }
  const id = currentConvId;
  if (!id) { renderModelEffort(); return; }
  el.disabled = true;
  try {
    const savedEffort = v === "inherit" ? null : v;
    const body = { scope: "private", window_id: id, native, reasoning_effort: savedEffort };
    if (hasCap && row?.key) body.model_key = row.key;
    await api("PUT", "/api/settings/siwc_reasoning_effort", body);
    const conv = conversations.find(c => c.id === id);
    if (conv) {
      conv[native ? 'ai302_effort' : 'reasoning_effort'] = v;
      if (hasCap) conv[native ? 'ai302_effort_explicit' : 'reasoning_effort_explicit'] = savedEffort;
    }
  } catch (err) {
    showToast(err?.message || "推理强度保存失败");
  } finally {
    el.disabled = false;
    renderModelEffort();
  }
}

async function syncCodexVerbosity() {
  const el = document.getElementById("codexVerbositySelect");
  if (!el) return;
  ++_codexVerbositySyncSeq;
  const v = normalizeCodexVerbosityValue(el.value);
  el.value = v;
  localStorage.setItem("aion_codex_verbosity", v);
  try {
    await api("PUT", "/api/settings/codex_verbosity", { codex_verbosity: v });
  } catch (e) {
    console.warn("syncCodexVerbosity failed", e);
  }
}

async function syncTemperature() {
  const t = parseFloat($("tempSlider").value);
  await api("PUT", "/api/settings/temperature", { temperature: t });
}

// ── 语音唤醒通话模式 ──
let voiceEnabled = false;
let voiceInCall = false;
let voiceMicSource = 'local'; // 'local' = PC后端 sounddevice, 'remote' = 手机 getUserMedia

function isRemoteVoice() { return voiceMicSource === 'remote'; }

function onMicSourceChange() {
  const newSrc = $('voiceMicSource').value;
  // 如果正在运行，先关闭
  if (voiceEnabled) {
    $('voiceToggle').checked = false;
    if (voiceMicSource === 'remote') remoteVoice.stop();
    else fetch('/api/voice/toggle', { method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({enabled:false}) });
    voiceEnabled = false;
  }
  voiceMicSource = newSrc;
  localStorage.setItem('aion_voice_mic_source', newSrc);
  $('voiceStatus').textContent = '未开启';
}

async function toggleVoice() {
  const enabled = $('voiceToggle').checked;
  const wakeWord = $('voiceWakeWord').value.trim() || '老公';
  localStorage.setItem('aion_voice_enabled', enabled);
  localStorage.setItem('aion_voice_wakeword', wakeWord);

  if (isRemoteVoice()) {
    // 手机麦克风模式 — 全部在前端处理
    if (enabled) {
      await remoteVoice.start(wakeWord);
    } else {
      remoteVoice.stop();
    }
  } else {
    // PC 后端模式 — 调后端 API
    try {
      await fetch('/api/voice/toggle', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ enabled, wake_word: wakeWord })
      });
      voiceEnabled = enabled;
      $('voiceStatus').textContent = enabled ? '正在校准...' : '未开启';
    } catch(e) { console.error('Voice toggle error:', e); }
  }
}

function updateVoiceWakeWord() {
  const ww = $('voiceWakeWord').value.trim();
  localStorage.setItem('aion_voice_wakeword', ww);
  if (voiceEnabled) toggleVoice();
}

function voiceHangup() {
  if (isRemoteVoice()) {
    remoteVoice.hangup();
  } else {
    fetch('/api/voice/toggle', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ enabled: true, wake_word: $('voiceWakeWord').value.trim() || '老公' })
    });
  }
}

// 通知语音模块 AI 说话状态（自动分发到 local 或 remote 或视频通话）
function notifyVoiceAiSpeaking(speaking) {
  // 视频通话模式优先
  if (typeof videoCall !== 'undefined' && videoCall.active) {
    videoCall.setAiSpeaking(speaking);
    return;
  }
  if (isRemoteVoice() && remoteVoice.enabled) {
    remoteVoice.setAiSpeaking(speaking);
  } else {
    fetch('/api/voice/ai-speaking', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ speaking })
    });
  }
}

function notifyVoiceCamCheckStart() {
  if (isRemoteVoice() && remoteVoice.enabled) {
    remoteVoice.aiSpeaking = true;
  } else {
    fetch('/api/voice/cam-check-start', { method: 'POST' });
  }
}

function updateVoiceUI(data) {
  const ind = $('voiceIndicator');
  const txt = $('voiceIndicatorText');
  const btn = $('voiceHangupBtn');
  const status = $('voiceStatus');

  if (!data.enabled) {
    voiceEnabled = false;
    voiceInCall = false;
    ind.className = 'voice-indicator';
    btn.style.display = 'none';
    if (status) status.textContent = '未开启';
    return;
  }

  voiceEnabled = true;
  ind.classList.add('active');

  switch (data.status) {
    case 'calibrating':
      ind.className = 'voice-indicator active waiting';
      txt.textContent = '🔧 校准环境噪音...';
      btn.style.display = 'none';
      if (status) status.textContent = '校准中...';
      break;
    case 'waiting':
      ind.className = 'voice-indicator active waiting';
      txt.textContent = '🎙 等待唤醒词「' + (data.wake_word || '老公') + '」...';
      btn.style.display = 'none';
      voiceInCall = false;
      if (status) status.textContent = '监听中';
      break;
    case 'wakeup':
      ind.className = 'voice-indicator active in-call';
      txt.textContent = '📞 唤醒成功！通话开始';
      btn.style.display = 'inline-block';
      voiceInCall = true;
      if (status) status.textContent = '通话中';
      // 播放唤醒回复音频
      playWakeupReply();
      break;
    case 'listening_cmd':
      ind.className = 'voice-indicator active in-call';
      txt.textContent = '🎧 聆听中... (停顿3秒结束一句话)';
      btn.style.display = 'inline-block';
      voiceInCall = true;
      break;
    case 'recognizing':
      ind.className = 'voice-indicator active in-call';
      txt.textContent = '💬 识别中...';
      break;
    case 'ai_thinking':
      ind.className = 'voice-indicator active ai-speaking';
      txt.textContent = '🤖 AI 思考中...';
      break;
    case 'hangup':
      ind.className = 'voice-indicator active waiting';
      txt.textContent = '📞 ' + (data.message || '通话结束');
      btn.style.display = 'none';
      voiceInCall = false;
      if (status) status.textContent = '监听中';
      setTimeout(() => {
        if (voiceEnabled && !voiceInCall) {
          txt.textContent = '🎙 等待唤醒词...';
        }
      }, 2000);
      break;
    default:
      txt.textContent = data.message || '语音监听中...';
  }
}

async function playWakeupReply() {
  // 播放唤醒应答音频
  try {
    const audio = new Audio('/public/AIonResponse.mp3');
    notifyVoiceAiSpeaking(true);
    audio.onended = () => { notifyVoiceAiSpeaking(false); };
    audio.onerror = () => { notifyVoiceAiSpeaking(false); };
    await audio.play().catch(() => { notifyVoiceAiSpeaking(false); });
  } catch(e) {
    notifyVoiceAiSpeaking(false);
  }
}

// ══════════════════════════════════════════════════
// ── RemoteVoice: 手机麦克风录音 + VAD + ASR ──
// ══════════════════════════════════════════════════
const remoteVoice = {
  enabled: false,
  inCall: false,
  aiSpeaking: false,
  wakeWord: '老公',
  _stream: null,
  _ctx: null,
  _processor: null,
  _sampleRate: 48000,
  _useNative: false,  // true = Android App 原生桥接
  // VAD state
  _frames: [],
  _speechN: 0,
  _silenceN: 0,
  _isRecording: false,
  _waitN: 0,
  _processing: false,
  // 噪音基线（前 20 帧自动校准）
  _noiseFloor: 0.005,
  _calibFrames: [],
  _calibrated: false,

  async start(wakeWord) {
    if (this.enabled) return;
    this.wakeWord = wakeWord;
    this.inCall = false;
    this.aiSpeaking = false;
    this._processing = false;
    this._calibrated = false;
    this._calibFrames = [];
    this._useNative = false;

    // 优先用 Android 原生桥接（不需要 HTTPS）
    if (window.AionAudio) {
      const ok = window.AionAudio.start();
      if (ok) {
        this._useNative = true;
        this._sampleRate = 16000;
        this._resetVAD();
        this.enabled = true;
        voiceEnabled = true;
        updateVoiceUI({ enabled: true, status: 'calibrating' });
        console.log('[RemoteVoice] Started with native AudioBridge, 16kHz');
        return;
      }
      console.warn('[RemoteVoice] Native bridge start failed, trying getUserMedia...');
    }

    // 回退到 getUserMedia（需要 HTTPS 安全上下文）
    try {
      this._stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true }
      });
    } catch(e) {
      console.error('[RemoteVoice] getUserMedia failed:', e);
      (typeof aionAlert === 'function' ? aionAlert : alert)('无法访问麦克风。如果在 App 外使用，需要 HTTPS 页面才能调用麦克风。');
      $('voiceToggle').checked = false;
      return;
    }

    this._ctx = new (window.AudioContext || window.webkitAudioContext)();
    this._sampleRate = this._ctx.sampleRate;
    const source = this._ctx.createMediaStreamSource(this._stream);
    this._processor = this._ctx.createScriptProcessor(2048, 1, 1);
    this._resetVAD();
    this.enabled = true;
    voiceEnabled = true;

    this._processor.onaudioprocess = (e) => this._onAudioFrame(e.inputBuffer.getChannelData(0));
    source.connect(this._processor);
    this._processor.connect(this._ctx.destination);

    updateVoiceUI({ enabled: true, status: 'calibrating' });
    console.log(`[RemoteVoice] Started with getUserMedia, sampleRate=${this._sampleRate}`);
  },

  stop() {
    this.enabled = false;
    this.inCall = false;
    this.aiSpeaking = false;
    voiceEnabled = false;
    voiceInCall = false;
    if (this._useNative && window.AionAudio) {
      window.AionAudio.stop();
      this._useNative = false;
    }
    if (this._processor) { this._processor.disconnect(); this._processor = null; }
    if (this._ctx) { this._ctx.close().catch(()=>{}); this._ctx = null; }
    if (this._stream) { this._stream.getTracks().forEach(t => t.stop()); this._stream = null; }
    updateVoiceUI({ enabled: false, status: 'off' });
    console.log('[RemoteVoice] Stopped');
  },

  hangup() {
    this.inCall = false;
    this.aiSpeaking = false;
    this._resetVAD();
    updateVoiceUI({ enabled: true, status: 'hangup', message: '手动挂断' });
    setTimeout(() => {
      if (this.enabled) updateVoiceUI({ enabled: true, status: 'waiting', wake_word: this.wakeWord });
    }, 2000);
  },

  setAiSpeaking(speaking) {
    this.aiSpeaking = speaking;
    if (!speaking && this.inCall && !this._processing) {
      this._resetVAD();
      updateVoiceUI({ enabled: true, status: 'listening_cmd', message: '聆听中...' });
    }
  },

  _resetVAD() {
    this._frames = [];
    this._speechN = 0;
    this._silenceN = 0;
    this._isRecording = false;
    this._waitN = 0;
  },

  // Android 原生桥接推送的音频帧（由 Java evaluateJavascript 调用）
  _onNativeChunk(b64) {
    if (!this.enabled || this._processing) return;
    // 视频通话进行中时，音频由 videoCall 模块处理，这里跳过
    if (typeof videoCall !== 'undefined' && videoCall.active) return;
    // 解码 base64 → Int16 → Float32
    const binary = atob(b64);
    const len = binary.length / 2;
    const float32 = new Float32Array(len);
    for (let i = 0; i < len; i++) {
      const lo = binary.charCodeAt(i * 2);
      const hi = binary.charCodeAt(i * 2 + 1);
      const int16 = (hi << 8) | lo;
      float32[i] = int16 >= 32768 ? (int16 - 65536) / 32768 : int16 / 32768;
    }
    this._onAudioFrame(float32);
  },

  // 统一音频处理入口（getUserMedia 和原生桥接共用）
  _onAudioFrame(input) {
    if (!this.enabled || this._processing) return;
    // 视频通话进行中时跳过
    if (typeof videoCall !== 'undefined' && videoCall.active) return;
    const energy = input.reduce((s, v) => s + Math.abs(v), 0) / input.length;

    // 校准阶段：前 20 帧（约 0.85 秒）采集噪音基线
    if (!this._calibrated) {
      this._calibFrames.push(energy);
      if (this._calibFrames.length >= 20) {
        const avg = this._calibFrames.reduce((a, b) => a + b, 0) / this._calibFrames.length;
        this._noiseFloor = Math.max(avg * 2.5, 0.003);  // 噪音的 2.5 倍作为阈值，最低 0.003
        this._calibrated = true;
        console.log(`[RemoteVoice] Calibrated: noiseFloor=${this._noiseFloor.toFixed(5)}`);
        updateVoiceUI({ enabled: true, status: 'waiting', wake_word: this.wakeWord });
      }
      return;
    }

    // AI 在说话时跳过
    if (this.aiSpeaking) { this._resetVAD(); return; }

    const isSpeech = energy > this._noiseFloor;

    // 每帧约 2048/48000 = 42.7ms
    // 通话短句约 0.8s 截断，长句约 1.2s；唤醒词保持约 0.85s。
    // waitLimit: 唤醒 ~15s(350帧), 通话 ~60s(1400帧)
    const frameMs = input.length / this._sampleRate * 1000;
    const recordedMs = this._frames.length * frameMs;
    const silenceLimit = this.inCall
      ? Math.ceil((recordedMs < 2000 ? 800 : 1200) / frameMs)
      : 20;
    const waitLimit = this.inCall ? 1400 : 350;

    if (!this._isRecording) {
      if (isSpeech) {
        this._speechN++;
        this._frames.push(new Float32Array(input));
        if (this._speechN >= 8) {  // ~340ms 确认是语音
          this._isRecording = true;
          this._silenceN = 0;
        }
      } else {
        this._speechN = 0;
        this._frames = [];
        this._waitN++;
        if (this._waitN > waitLimit) {
          if (this.inCall) {
            // 通话超时
            this.inCall = false;
            updateVoiceUI({ enabled: true, status: 'hangup', message: '通话超时结束' });
            setTimeout(() => {
              if (this.enabled) updateVoiceUI({ enabled: true, status: 'waiting', wake_word: this.wakeWord });
            }, 2000);
          }
          this._resetVAD();
        }
      }
    } else {
      this._frames.push(new Float32Array(input));
      if (!isSpeech) {
        this._silenceN++;
        if (this._silenceN > silenceLimit) {
          this._processAudio();
        }
      } else {
        this._silenceN = 0;
      }
      // 最长 30 秒（帧大小: getUserMedia=2048, 原生=640）
      const frameSize = this._useNative ? 640 : 2048;
      if (this._frames.length > Math.ceil(30 * this._sampleRate / frameSize)) {
        this._processAudio();
      }
    }
  },

  async _processAudio() {
    if (this._processing) return;
    this._processing = true;

    const frames = this._frames;
    this._resetVAD();

    // 合并帧
    const total = frames.reduce((s, f) => s + f.length, 0);
    const audio = new Float32Array(total);
    let offset = 0;
    for (const f of frames) { audio.set(f, offset); offset += f.length; }

    const duration = total / this._sampleRate;
    // 计算最大振幅（调试用）
    let maxAmp = 0;
    for (let i = 0; i < audio.length; i++) maxAmp = Math.max(maxAmp, Math.abs(audio[i]));
    console.log(`[RemoteVoice] Recorded ${duration.toFixed(1)}s, ${total} samples, maxAmp=${maxAmp.toFixed(4)}, sr=${this._sampleRate}, native=${this._useNative}`);
    if (duration < 0.3) { this._processing = false; return; }

    // 转 WAV
    const wav = this._encodeWAV(audio);
    console.log(`[RemoteVoice] WAV size: ${wav.byteLength} bytes`);

    updateVoiceUI({ enabled: true, status: 'recognizing', message: '识别中...' });

    try {
      const form = new FormData();
      form.append('file', new Blob([wav], { type: 'audio/wav' }), 'audio.wav');
      const resp = await fetch('/api/voice/remote-asr', { method: 'POST', body: form });
      console.log(`[RemoteVoice] ASR response status: ${resp.status}`);
      const data = await resp.json();
      const text = (data.text || '').trim();
      console.log(`[RemoteVoice] ASR result: text="${text}", error=${data.error || 'none'}, inCall=${this.inCall}`);

      if (!text) {
        console.warn(`[RemoteVoice] ASR returned empty text. duration=${duration.toFixed(1)}s, maxAmp=${maxAmp.toFixed(4)}`);
        this._processing = false;
        this._resumeListening();
        return;
      }

      if (!this.inCall) {
        // 待命模式 — 检查唤醒词
        if (text.includes(this.wakeWord)) {
          console.log('[RemoteVoice] Wakeup!');
          this.inCall = true;
          this.aiSpeaking = true;
          updateVoiceUI({ enabled: true, status: 'wakeup', message: '唤醒成功！' });
        } else {
          updateVoiceUI({ enabled: true, status: 'waiting', wake_word: this.wakeWord });
        }
      } else {
        // 通话模式 — 检查挂断
        const hangupWords = ['再见', '拜拜', '挂断', '结束通话', '挂了'];
        if (hangupWords.some(kw => text.includes(kw))) {
          this.inCall = false;
          this.aiSpeaking = false;
          updateVoiceUI({ enabled: true, status: 'hangup', message: '通话结束' });
          await this._sendToChat(text);
          setTimeout(() => {
            if (this.enabled) updateVoiceUI({ enabled: true, status: 'waiting', wake_word: this.wakeWord });
          }, 2000);
        } else {
          // 发送到聊天
          console.log(`[RemoteVoice] Sending to chat: "${text}", currentConvId=${currentConvId}, sending=${sending}`);
          this.aiSpeaking = true;
          updateVoiceUI({ enabled: true, status: 'ai_thinking', message: 'AI 思考中...' });
          await this._sendToChat(text);
        }
      }
    } catch(e) {
      console.error('[RemoteVoice] ASR error:', e);
      // 出错时在状态栏显示错误信息（方便手机端看）
      updateVoiceUI({ enabled: true, status: 'listening_cmd', message: '⚠ ASR出错: ' + (e.message || e) });
    }

    this._processing = false;
  },

  _resumeListening() {
    if (this.inCall) {
      updateVoiceUI({ enabled: true, status: 'listening_cmd', message: '聆听中...' });
    } else {
      updateVoiceUI({ enabled: true, status: 'waiting', wake_word: this.wakeWord });
    }
  },

  async _sendToChat(text) {
    console.log(`[RemoteVoice] _sendToChat: text="${text}", currentConvId=${currentConvId}, sending=${sending}`);

    // 没有当前对话时自动创建一个
    if (!currentConvId) {
      try {
        const conv = await api("POST", "/api/conversations");
        conversations.unshift(conv);
        await selectConv(conv.id);
        console.log(`[RemoteVoice] Auto-created conversation: ${conv.id}`);
      } catch(e) {
        console.error('[RemoteVoice] Failed to create conversation:', e);
        this.aiSpeaking = false;
        this._resumeListening();
        return;
      }
    }

    // 如果上一条还在发送中，等最多 5 秒
    if (sending) {
      let waited = 0;
      while (sending && waited < 5000) {
        await new Promise(r => setTimeout(r, 200));
        waited += 200;
      }
      if (sending) {
        console.warn('[RemoteVoice] Still sending after 5s, skip');
        this.aiSpeaking = false;
        this._resumeListening();
        return;
      }
    }

    $('input').value = text;
    send();
  },

  _encodeWAV(samples) {
    const sr = this._sampleRate;
    const buf = new ArrayBuffer(44 + samples.length * 2);
    const v = new DataView(buf);
    const w = (o, s) => { for (let i = 0; i < s.length; i++) v.setUint8(o + i, s.charCodeAt(i)); };
    w(0, 'RIFF');
    v.setUint32(4, 36 + samples.length * 2, true);
    w(8, 'WAVE');
    w(12, 'fmt ');
    v.setUint32(16, 16, true);
    v.setUint16(20, 1, true);       // PCM
    v.setUint16(22, 1, true);       // mono
    v.setUint32(24, sr, true);
    v.setUint32(28, sr * 2, true);
    v.setUint16(32, 2, true);
    v.setUint16(34, 16, true);
    w(36, 'data');
    v.setUint32(40, samples.length * 2, true);
    for (let i = 0; i < samples.length; i++) {
      const s = Math.max(-1, Math.min(1, samples[i]));
      v.setInt16(44 + i * 2, s < 0 ? s * 0x8000 : s * 0x7FFF, true);
    }
    return buf;
  }
};

// 初始化语音设置
(function initVoice() {
  const ww = localStorage.getItem('aion_voice_wakeword') || '老公';
  $('voiceWakeWord').value = ww;
  // 自动检测：App 内或移动端默认用手机麦克风
  const ua = navigator.userAgent;
  const isApp = ua.includes('AionChatApp');
  const isMobile = /Android|iPhone|iPad/i.test(ua);
  const savedSrc = localStorage.getItem('aion_voice_mic_source');
  if (savedSrc) {
    voiceMicSource = savedSrc;
  } else if (isApp || isMobile) {
    voiceMicSource = 'remote';
  }
  $('voiceMicSource').value = voiceMicSource;
})();

// ── CLI 工具调用开关（通话、生图、生歌统一由工具能力管理） ──
async function toggleGeminiCliTools() {
  const enabled = $('geminiCliToolsToggle').checked;
  try {
    await fetch('/api/settings/gemini-cli-tools', {
      method: 'PUT',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ enabled })
    });
  } catch(e) { console.warn('保存 CLI 工具设置失败', e); }
}
(async function initGeminiCliToolsToggle() {
  try {
    const r = await fetch('/api/settings/gemini-cli-tools');
    const d = await r.json();
    $('geminiCliToolsToggle').checked = !!d.gemini_cli_tools_enabled;
  } catch(e) {}
})();

// ── TTS 语音合成（服务端流式 TTS via WebSocket） ──
let ttsEnabled = localStorage.getItem('aion_tts_enabled') === 'true';
let ttsVoiceId = localStorage.getItem('aion_tts_voice') || '';
let ttsAudio = window.createAionTtsAudio ? window.createAionTtsAudio() : new Audio();
let ttsPlaying = false;
let ttsResumeTimer = null;
let ttsManualStop = false;
// 分段播放队列：{ msgId: { nextPlay: 0, chunks: {seq: url}, playing: bool } }
let ttsChunkQueues = {};
let ttsPlayOrder = []; // 按到达顺序记录 msgId，确保跨消息顺序播放
let ttsAcceptAfter = Date.now() / 1000;
let ttsPlaybackActiveAt = Date.now() / 1000;
const ttsSuppressedMsgIds = new Set();

function clearTTSResumeTimer() {
  if (ttsResumeTimer) {
    clearTimeout(ttsResumeTimer);
    ttsResumeTimer = null;
  }
}

function scheduleTTSResume() {
  if (ttsManualStop || !ttsPlaying || !ttsAudio.src || ttsAudio.ended || !ttsAudio.paused) return;
  if (ttsResumeTimer) return;
  ttsResumeTimer = setTimeout(() => {
    ttsResumeTimer = null;
    if (ttsManualStop || !ttsPlaying || !ttsAudio.src || ttsAudio.ended || !ttsAudio.paused) return;
    ttsAudio.play().catch(() => {
      scheduleTTSResume();
    });
  }, 1500);
}

function isTTSPlaybackAllowed() {
  return window.AionTtsAudio?.isForeground?.() !== false;
}

function stopLiveTTSQueue() {
  window.AionTtsAudio?.stopAutoPlayback?.();
  ttsManualStop = true;
  clearTTSResumeTimer();
  ttsAudio.pause();
  ttsAudio.endSpeech?.();
  ttsAudio.src = '';
  ttsChunkQueues = {};
  ttsPlayOrder = [];
  ttsPlaying = false;
  if (voiceInCall || (typeof videoCall !== 'undefined' && videoCall.active)) {
    notifyVoiceAiSpeaking(false);
  }
  if (window.VoiceCall && window.VoiceCall.handleTTSEnd) {
    window.VoiceCall.handleTTSEnd({ surface: "private" });
  }
}

function cancelTTSMessage(msgId) {
  if (!msgId) return;
  suppressTTSMsg(msgId);
  const index = ttsPlayOrder.indexOf(msgId);
  if (index === 0) stopLiveTTSQueue();
  else if (index > 0) {
    delete ttsChunkQueues[msgId];
    ttsPlayOrder.splice(index, 1);
  }
}

function suppressTTSMsg(msgId) {
  if (msgId) ttsSuppressedMsgIds.add(msgId);
}

function shouldAcceptTTSMsg(msgId, createdAt, targetClientId) {
  if (!msgId || ttsSuppressedMsgIds.has(msgId)) return false;
  if (targetClientId && targetClientId !== _clientId) return false;
  const ts = Number(createdAt || 0);
  if (ts && ts < ttsAcceptAfter) {
    suppressTTSMsg(msgId);
    return false;
  }
  return true;
}

function _sendTTSState() {
  window.AionTtsAudio?.setAutoPlaybackState?.(ttsEnabled, ttsVoiceId, ttsPlaybackActiveAt);
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({
      type: 'tts_state',
      enabled: ttsEnabled,
      voice: ttsVoiceId,
      can_play: isTTSPlaybackAllowed(),
      active_at: ttsPlaybackActiveAt,
      client_id: _clientId
    }));
  }
}

function refreshTTSPlaybackState() {
  _sendTTSState();
}

let ttsPlaybackStateLastSent = 0;
function bumpTTSPlaybackState() {
  const now = Date.now();
  if (now - ttsPlaybackStateLastSent < 1000) return;
  ttsPlaybackStateLastSent = now;
  ttsPlaybackActiveAt = now / 1000;
  _sendTTSState();
}

document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'hidden') refreshTTSPlaybackState();
  else {
    bumpTTSPlaybackState();
    reconcilePrivateSync();
    loadSystemLogs();
  }
});
window.addEventListener('pagehide', refreshTTSPlaybackState);
window.addEventListener('pageshow', bumpTTSPlaybackState);
document.addEventListener('freeze', refreshTTSPlaybackState);
window.addEventListener('focus', bumpTTSPlaybackState);
document.addEventListener('pointerdown', bumpTTSPlaybackState, { passive: true });
document.addEventListener('keydown', bumpTTSPlaybackState);

function toggleTTS() {
  ttsEnabled = $('ttsToggle').checked;
  localStorage.setItem('aion_tts_enabled', ttsEnabled);
  ttsAcceptAfter = Date.now() / 1000;
  ttsPlaybackActiveAt = ttsAcceptAfter;
  _sendTTSState();
  if (!ttsEnabled) {
    stopLiveTTSQueue();
  }
}

function changeTTSVoice() {
  ttsVoiceId = $('ttsVoiceSelect').value;
  localStorage.setItem('aion_tts_voice', ttsVoiceId);
  ttsPlaybackActiveAt = Date.now() / 1000;
  _sendTTSState();
}

async function refreshTTSVoices() {
  try {
    const data = await api("GET", "/api/tts/voices");
    const sel = $('ttsVoiceSelect');
    ttsVoiceId = TTSVoices.populate(sel, data.voices || [], ttsVoiceId);
    sel.title = data.error || '';
    localStorage.setItem('aion_tts_voice', ttsVoiceId);
    _sendTTSState();
  } catch(e) {
    console.error('刷新TTS音色失败:', e);
  }
}

function privateVoiceCallSpeakerName() {
  return (worldBook && worldBook.ai_name) || "AI";
}

let _pendingVoiceCallSendMeta = null;

window.PrivateVoiceCallAdapter = {
  getDefaultSpeakerName() {
    return privateVoiceCallSpeakerName();
  },
  getSpeakerName(sender) {
    return sender === "user" ? ((worldBook && worldBook.user_name) || "用户") : privateVoiceCallSpeakerName();
  },
  speakerForMessage() {
    return "assistant";
  },
  interruptTTS(msgId) {
    const activeMsgId = msgId || ttsPlayOrder[0] || "";
    window.VoiceCall?.reportInterruption?.({
      surface: "private",
      targetId: currentConvId || "",
      msgId: activeMsgId,
      chunkQueues: ttsChunkQueues,
      playOrder: ttsPlayOrder,
    });
    suppressTTSMsg(activeMsgId);
    stopLiveTTSQueue();
  },
  async sendText(text, meta = null) {
    const content = String(text || "").trim();
    if (!content) return;
    if (!currentConvId) {
      const conv = await api("POST", "/api/conversations");
      conversations.unshift(conv);
      await selectConv(conv.id);
    }
    let waited = 0;
    while (sending && waited < 10000) {
      await new Promise(resolve => setTimeout(resolve, 200));
      waited += 200;
    }
    if (sending) throw new Error("上一条消息仍在发送");

    const input = $("input");
    const ttsToggleEl = $("ttsToggle");
    const previousText = input ? input.value : "";
    const previousTtsEnabled = ttsEnabled;
    ttsEnabled = true;
    if (ttsToggleEl) ttsToggleEl.checked = true;
    ttsPlaybackActiveAt = Date.now() / 1000;
    _sendTTSState();
    if (input) {
      input.value = content;
      autoResize(input);
      _updateSendBtnState();
    }
    _pendingVoiceCallSendMeta = meta && typeof meta === "object" ? meta : { voiceCall: true, prosody: null };
    try {
      await send();
    } finally {
      _pendingVoiceCallSendMeta = null;
      ttsEnabled = previousTtsEnabled;
      if (ttsToggleEl) ttsToggleEl.checked = previousTtsEnabled;
      ttsPlaybackActiveAt = Date.now() / 1000;
      _sendTTSState();
      if (input && !sending && input.value === content) {
        input.value = previousText;
        autoResize(input);
        _updateSendBtnState();
      }
    }
  }
};

function _notifyVoiceCallPrivateTTSStart(msgId, seq, item) {
  if (!window.VoiceCall || !window.VoiceCall.handleTTSChunkStart) return;
  window.VoiceCall.handleTTSChunkStart({
    surface: "private",
    msgId,
    seq,
    url: item?.url || item,
    text: item?.text || "",
    sender: "assistant",
    speakerName: privateVoiceCallSpeakerName()
  });
}

function _notifyVoiceCallPrivateTTSEnd() {
  if (window.VoiceCall && window.VoiceCall.handleTTSEnd) {
    window.VoiceCall.handleTTSEnd({ surface: "private" });
  }
}

function enqueueTTSChunk(msgId, seq, url, createdAt, targetClientId, text = "", expressive = false, parentMsgId = "") {
  const isChatroomTTS = msgId.startsWith('cm_');
  const voiceCallActive = !!(window.VoiceCall && window.VoiceCall.isActive && window.VoiceCall.isActive());
  if (!expressive && !isChatroomTTS && !ttsEnabled && !voiceCallActive && !(typeof videoCall !== 'undefined' && videoCall.active)) return;
  if (parentMsgId && ttsSuppressedMsgIds.has(parentMsgId)) return;
  // 忽略小剧场的 TTS（tm_ 前缀），避免重复播放
  if (msgId.startsWith('tm_')) return;
  if (!shouldAcceptTTSMsg(msgId, createdAt, targetClientId)) return;
  if (!ttsChunkQueues[msgId]) {
    ttsChunkQueues[msgId] = { nextPlay: 0, chunks: {} };
    ttsPlayOrder.push(msgId);
  }
  const q = ttsChunkQueues[msgId];
  q.chunks[seq] = { url, text: text || "" };
  q.expressive = expressive;
  if (ttsAudio.isNativeAudio && !expressive && msgId.startsWith('msg_')) {
    q.firstAudioReceivedAt ??= performance.now();
  }
  ttsAudio.prefetchQueued?.(ttsChunkQueues, ttsPlayOrder);
  // 通话中时通知语音模块 AI 开始说话
  if ((voiceInCall || (typeof videoCall !== 'undefined' && videoCall.active)) && !ttsPlaying) {
    notifyVoiceAiSpeaking(true);
  }
  if (!ttsPlaying) playNextTTSChunk();
}

async function playNextTTSChunk() {
  ttsAudio.prefetchQueued?.(ttsChunkQueues, ttsPlayOrder);
  const hasChatroomTTS = ttsPlayOrder.some(id => id.startsWith('cm_'));
  const voiceCallActive = !!(window.VoiceCall && window.VoiceCall.isActive && window.VoiceCall.isActive());
  if (!hasChatroomTTS && !ttsEnabled && !Object.values(ttsChunkQueues).some(q => q.expressive) && !voiceCallActive && !(typeof videoCall !== 'undefined' && videoCall.active)) { ttsAudio.endSpeech?.(); ttsPlaying = false; return; }

  // 找到当前应该播放的 msgId
  while (ttsPlayOrder.length > 0) {
    const msgId = ttsPlayOrder[0];
    const q = ttsChunkQueues[msgId];
    if (!q) { ttsPlayOrder.shift(); continue; }

    const nextSeq = q.nextPlay;
    let chunk = q.chunks[nextSeq];
    let url = chunk && typeof chunk === "object" ? chunk.url : chunk;
    if (url === undefined) {
      // 如果该消息已标记完成且所有分段已播完，清理并继续下一条
      if (q.finished) {
        const maxSeq = Object.keys(q.chunks).length > 0 ? Math.max(...Object.keys(q.chunks).map(Number)) : -1;
        if (nextSeq > maxSeq) {
          ttsAudio.endSpeech?.();
          ttsPlayOrder.shift();
          delete ttsChunkQueues[msgId];
          continue; // 继续处理下一条消息
        }
        while (q.nextPlay <= maxSeq && q.chunks[q.nextPlay] === undefined) q.nextPlay++;
        if (q.nextPlay > maxSeq) {
          ttsAudio.endSpeech?.();
          ttsPlayOrder.shift();
          delete ttsChunkQueues[msgId];
          continue;
        }
        chunk = q.chunks[q.nextPlay];
        url = chunk && typeof chunk === "object" ? chunk.url : chunk;
      }
      if (url === undefined) {
        // 下一个分段还没到，等待
        ttsPlaying = false;
        return;
      }
    }

    // 播放这个分段
    ttsPlaying = true;
    ttsManualStop = false;
    clearTTSResumeTimer();
	    try {
	      const localOnly = !!(q.expressive && window.AionOfflineChat?.isOffline?.() && typeof ttsAudio.playLocal === 'function');
	      ttsAudio.beginSpeech?.();
	      ttsAudio.src = url;
	      _notifyVoiceCallPrivateTTSStart(msgId, q.nextPlay, chunk);
	      ttsAudio.onended = () => {
	        const playedSeq = q.nextPlay;
	        (q.offlinePlayed ||= new Set()).add(q.nextPlay);
	        window.AionTtsReplayPlaylist?.rememberFinished?.(msgId, q);
	        window.VoiceCall?.reportTTSPlayed?.(msgId, playedSeq, { ws: typeof ws !== 'undefined' ? ws : null });
	        clearTTSResumeTimer();
	        ttsPlaying = false;
	        q.nextPlay++;
	        if (window.VoiceCall && window.VoiceCall.handleTTSChunkEnd) {
	          window.VoiceCall.handleTTSChunkEnd({ surface: "private", msgId });
	        }
	        playNextTTSChunk();
	      };
	      ttsAudio.onerror = () => {
	        if (localOnly && typeof showToast === 'function') showToast('这条语音没有缓存在手机上');
	        clearTTSResumeTimer();
	        ttsPlaying = false;
	        q.nextPlay++;
	        if (window.VoiceCall && window.VoiceCall.handleTTSChunkEnd) {
	          window.VoiceCall.handleTTSChunkEnd({ surface: "private", msgId });
	        }
	        playNextTTSChunk();
	      };
      ttsAudio.onplaying = () => {
        clearTTSResumeTimer();
        if (q.firstAudioReceivedAt == null || q.nativeStartLogged || ttsChunkQueues[msgId] !== q) return;
        q.nativeStartLogged = true;
        // 原生 MediaPlayer.start() 回执，不代表扬声器已经发出第一声。
        console.info('[reply-timing] private-audio ' + JSON.stringify({
          message_id: msgId,
          received_at_ms: Math.round(q.firstAudioReceivedAt),
          native_started_at_ms: Math.round(performance.now()),
        }));
      };
      ttsAudio.onpause = () => {
        if (ttsAudio.ended) return;
        scheduleTTSResume();
      };
      await (localOnly ? ttsAudio.playLocal() : ttsAudio.play()).catch(() => {
        if (localOnly) {
          if (typeof showToast === 'function') showToast('这条语音没有缓存在手机上');
          clearTTSResumeTimer();
          ttsPlaying = false;
          q.nextPlay++;
          playNextTTSChunk();
          return;
        }
        // 外部 App 抢占音频焦点时，play() 可能会短暂失败；保留当前分片，等待焦点恢复。
        scheduleTTSResume();
      });
      return;
    } catch(e) {
      console.error('TTS chunk播放失败:', e);
      ttsPlaying = false;
      q.nextPlay++;
    }
  }

  // 所有消息播完
  ttsAudio.endSpeech?.();
  ttsPlaying = false;
	  if (voiceInCall || (typeof videoCall !== 'undefined' && videoCall.active)) {
	    notifyVoiceAiSpeaking(false);
	  }
	  _notifyVoiceCallPrivateTTSEnd();
	}

function finishTTSForMsg(msgId, createdAt, targetClientId) {
  if (targetClientId && targetClientId !== _clientId) return;
  const ts = Number(createdAt || 0);
  if (ttsSuppressedMsgIds.has(msgId) || (ts && ts < ttsAcceptAfter)) {
    return;
  }
  // 标记某条消息的 TTS 分段全部到达，如果已经播完所有分段则清理
  const q = ttsChunkQueues[msgId];
  if (!q) return;
  window.AionTtsReplayPlaylist?.remember(msgId, Object.keys(q.chunks).map(Number).sort((a, b) => a - b)
    .map(seq => typeof q.chunks[seq] === 'object' ? q.chunks[seq].url : q.chunks[seq]));
  q.offlineDone = true;
  window.AionTtsReplayPlaylist?.rememberFinished?.(msgId, q);
  q.finished = true;
  _cleanupFinishedTTS();
}

function finishPendingTTS() {
  for (const queue of Object.values(ttsChunkQueues)) queue.finished = true;
  _cleanupFinishedTTS();
}

function _cleanupFinishedTTS() {
  while (ttsPlayOrder.length > 0) {
    const msgId = ttsPlayOrder[0];
    const q = ttsChunkQueues[msgId];
    if (!q || !q.finished) break;
    // 检查是否所有分段都已播完
    const maxSeq = Object.keys(q.chunks).length > 0 ? Math.max(...Object.keys(q.chunks).map(Number)) : -1;
    if (q.nextPlay > maxSeq) {
      ttsAudio.endSpeech?.();
      ttsPlayOrder.shift();
      delete ttsChunkQueues[msgId];
    } else {
      break;
    }
  }
  // 收到结束通知后也要唤醒等待缺失分段的队列，让播放器跳过缺段。
  if (!ttsPlaying) {
    playNextTTSChunk();
  }
}

// 重听 TTS 音频（从服务器缓存播放，支持分段）
let replayAudio = window.createAionTtsAudio ? window.createAionTtsAudio() : new Audio();
let replayChunks = []; // 当前重听的分段URL列表
let replayIdx = 0;
let replayToken = 0;
let replayDiscoverPromise = null;
let replayAudit = null;
async function replayTTS(msgId) {
  try {
    const btn = document.querySelector(`#m_${msgId} .tts-replay-btn`);
    // 如果正在播放同一条，停止
    if (btn && btn.classList.contains('playing')) {
      replayAudio.pause();
      replayAudio.src = '';
      replayChunks = [];
      btn.classList.remove('playing');
      btn.classList.remove('synthesizing');
      btn.title = '重听语音';
      replayToken++;
      replayDiscoverPromise = null;
      return;
    }
    if (btn && btn.classList.contains('synthesizing')) return;
    // 停止之前的播放
    replayAudio.pause();
    replayChunks = [];
    document.querySelectorAll('.tts-replay-btn.playing').forEach(b => b.classList.remove('playing'));
    document.querySelectorAll('.tts-replay-btn.synthesizing').forEach(b => {
      b.classList.remove('synthesizing');
      b.title = '重听语音';
    });

    const token = ++replayToken;
    replayDiscoverPromise = null;
    replayAudit = { msgId, complete: false, local: false, heard: new Set() };
    const local = window.AionTtsReplayPlaylist?.offline?.(msgId);
    if (local?.length && typeof replayAudio.playLocal === 'function') {
      replayAudit.complete = replayAudit.local = true;
      replayAudio.beginSpeech?.();
      replayChunks = local;
      replayIdx = 0;
      if (btn) btn.classList.add('playing');
      _playReplayChunk(btn, token);
      return;
    }
    if (window.AionOfflineChat?.isOffline?.()) {
      if (typeof showToast === 'function') showToast('这条朗读没有完整缓存在手机上');
      return;
    }
    if (!replayAudio.isNativeAudio) try {
      replayAudio.muted = true;
      replayAudio.src = 'data:audio/wav;base64,UklGRigAAABXQVZFZm10IBIAAAABAAEARKwAAIhYAQACABAAAABkYXRhAgAAAAEA';
      await replayAudio.play().catch(() => {});
      replayAudio.pause();
      replayAudio.muted = false;
      replayAudio.removeAttribute('src');
      replayAudio.load();
    } catch (e) {}

    if (token !== replayToken) return;
    let hasCache = false;
    try {
      const head = await fetch(`/api/tts/audio/${msgId}_s0`, { method: 'HEAD' });
      hasCache = !!head.ok;
    } catch (e) { hasCache = false; }
    if (token !== replayToken) return;

    if (!hasCache) {
      if (btn) {
        btn.classList.add('synthesizing');
        btn.title = '正在合成语音…';
      }
      try {
        const msg = (typeof currentMessages !== 'undefined' ? currentMessages : []).find(m => m.id === msgId) || {};
        const text = String(msg.content || '').replace(/<meta>[\s\S]*?<\/meta>/g, '').trim();
        const voice = (typeof ttsVoiceId !== 'undefined' && ttsVoiceId) ? ttsVoiceId : '';
        const resp = await fetch('/api/tts/ensure', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ msg_id: msgId, text, voice, sender: 'aion' }),
        });
        const data = await resp.json().catch(() => ({}));
        if (token !== replayToken) return;
        if (!resp.ok || !data.ok) {
          if (btn) { btn.classList.remove('synthesizing'); btn.title = '重听语音'; }
          if (typeof showToast === 'function') showToast(data.error || data.detail || '语音合成失败');
          return;
        }
      } catch (e) {
        if (btn) { btn.classList.remove('synthesizing'); btn.title = '重听语音'; }
        if (typeof showToast === 'function') showToast('语音合成失败：' + (e.message || e));
        return;
      }
      if (btn) { btn.classList.remove('synthesizing'); btn.title = '重听语音'; }
    }
    if (token !== replayToken) return;

    replayChunks = [`/api/tts/audio/${msgId}_s0`];
    replayIdx = 0;
    if (btn) btn.classList.add('playing');
    _playReplayChunk(btn, token);

    replayDiscoverPromise = discoverReplayChunks(msgId).then(chunks => {
      if (token === replayToken && chunks.length) {
        replayAudit.complete = true;
        replayChunks = chunks;
        replayAudio.prefetch?.(chunks.slice(replayIdx, replayIdx + 3));
      }
      return chunks;
    }).catch(() => []);
  } catch(e) {
    console.error('重听TTS失败:', e);
  }
}

async function discoverReplayChunks(msgId) {
  if (window.AionTtsReplayPlaylist) return window.AionTtsReplayPlaylist.load(msgId, () => discoverLegacyReplayChunks(msgId));
  return discoverLegacyReplayChunks(msgId);
}

async function discoverLegacyReplayChunks(msgId) {
  const chunks = [];
  for (let i = 0; i < 50; i++) {
    const resp = await fetch(`/api/tts/audio/${msgId}_s${i}`, { method: 'HEAD' });
    if (resp.status === 404) return chunks;
    if (!resp.ok) throw new Error('语音分段加载失败');
    chunks.push(`/api/tts/audio/${msgId}_s${i}`);
  }
  return chunks;
}

function finishReplay(btn) {
  replayAudio.endSpeech?.();
  const audit = replayAudit;
  if (audit?.complete && replayChunks.every(url => audit.heard.has(url))) {
    window.AionTtsReplayPlaylist?.rememberHeard?.(audit.msgId, replayChunks);
  }
  replayAudit = null;
  if (btn) btn.classList.remove('playing');
  replayDiscoverPromise = null;
}

function _playReplayChunk(btn, token = replayToken) {
  if (token !== replayToken) return;
  if (replayIdx >= replayChunks.length) {
    if (replayDiscoverPromise) {
      const pending = replayDiscoverPromise;
      replayDiscoverPromise = null;
      pending.then(() => {
        if (token !== replayToken) return;
        if (replayIdx < replayChunks.length) _playReplayChunk(btn, token);
        else finishReplay(btn);
      }).catch(() => finishReplay(btn));
      return;
    }
    finishReplay(btn);
    return;
  }
  const url = replayChunks[replayIdx];
  const localOnly = replayAudit?.local;
  replayAudio.src = url;
  if (!localOnly) replayAudio.prefetch?.(replayChunks.slice(replayIdx, replayIdx + 3));
  replayAudio.onended = () => {
    if (token !== replayToken) return;
    replayAudit?.heard.add(url);
    replayIdx++;
    _playReplayChunk(btn, token);
  };
  replayAudio.onerror = () => {
    if (token !== replayToken) return;
    if (localOnly) {
      finishReplay(btn);
      if (typeof showToast === 'function') showToast('这条本地语音已被清理或无法播放');
      return;
    }
    replayIdx++;
    _playReplayChunk(btn, token);
  };
  (localOnly ? replayAudio.playLocal() : replayAudio.play()).catch((err) => {
    if (token !== replayToken) return;
    console.warn('[chat TTS] replay chunk play failed', {
      name: err?.name || '',
      message: err?.message || '',
      mediaCode: replayAudio.error?.code || 0,
      mediaMessage: replayAudio.error?.message || '',
      networkState: replayAudio.networkState,
      readyState: replayAudio.readyState,
      src: replayAudio.currentSrc || replayAudio.src || '',
    });
    finishReplay(btn);
  });
}


// ── 日程管理 → 已拆分为独立页面 ──
const _homePopups = import('/static/home-popups.js?v=20261126-21acbc').then(() => window.AionHomePopups);
function showAlarmPopup(data) {
  _homePopups.then(ui => ui.handleEvent({ type: 'schedule_alarm', data }));
}

async function api(method, url, body, options = {}) {
  const archive = window.AionOfflineChat;
  if (method === 'GET' && archive?.handles?.(url)) {
    return archive.read(url, () => fetchPrivateApi(method, url, body, {...options, timeoutMs: Math.min(options.timeoutMs || 4500, 4500)}));
  }
  if (archive?.isOffline?.()) {
    if (method === 'GET' && url === '/api/worldbook') return {};
    throw new Error('当前离线，此操作需要连到小家');
  }
  return fetchPrivateApi(method, url, body, options);
}

async function fetchPrivateApi(method, url, body, options) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), Number(options.timeoutMs || 15000));
  const opts = { method, headers: {"Content-Type": "application/json"}, signal: controller.signal };
  if (body !== undefined && body !== null) opts.body = JSON.stringify(body);
  try {
    const res = await fetch(url, opts);
    const text = await res.text();
    let payload = null;
    if (text) {
      try { payload = JSON.parse(text); }
      catch(e) { payload = { detail: text }; }
    }
    if (!res.ok) {
      throw Object.assign(new Error(payload?.detail || payload?.error || `请求失败 (${res.status})`), {status: res.status});
    }
    return payload;
  } catch(e) {
    if (e?.name === 'AbortError') throw new Error('网络响应超时，请稍后重试');
    throw e;
  } finally {
    clearTimeout(timer);
  }
}

function _dedupeMessagesById(messages) {
  const seen = new Map();
  const out = [];
  for (const msg of messages || []) {
    if (!msg || !msg.id) {
      out.push(msg);
      continue;
    }
    if (seen.has(msg.id)) {
      out[seen.get(msg.id)] = msg;
    } else {
      seen.set(msg.id, out.length);
      out.push(msg);
    }
  }
  return out;
}

function _replaceTempUserIfNeeded(msg) {
  if (!msg || msg.role !== "user") return false;
  const ti = currentMessages.findIndex(m => m.id === "temp_user" && m.conv_id === msg.conv_id);
  if (ti < 0) return false;
  currentMessages[ti] = msg;
  currentMessages = _dedupeMessagesById(currentMessages);
  return true;
}

function upsertCurrentMessage(msg, { replaceTempUser = false } = {}) {
  if (!msg || !msg.id) return "ignored";
  const existingIdx = currentMessages.findIndex(m => m.id === msg.id);
  if (existingIdx >= 0) {
    const existing = currentMessages[existingIdx];
    if (msg.role === "assistant" && msg.content === "..." && existing?.content && existing.content !== "...") {
      return "updated";
    }
    currentMessages[existingIdx] = msg;
    currentMessages = _dedupeMessagesById(currentMessages);
    return "updated";
  }
  if (replaceTempUser && _replaceTempUserIfNeeded(msg)) return "updated";
  currentMessages.push(msg);
  currentMessages = _dedupeMessagesById(currentMessages);
  return "inserted";
}

function setCurrentMessages(messages) {
  currentMessages = _dedupeMessagesById(messages);
  currentMessages.forEach(m => { if (m?.id && !String(m.id).startsWith("temp_")) serverMessageIds.add(m.id); });
}

// ── WebSocket 同步 ──
// 每条新连接都从“有缺口”开始：缺口真正补完（服务端说没有更多、需要整体重读时已重读成功）之前，
// 实时事件不能把游标带过还没补的事件。
let privateSyncLiveCursor = false;
let privateSyncGapGeneration = 0;
let privateSyncReplayAgain = false;

function rememberPrivateSyncSeq(event, { live = false } = {}) {
  if (live && !privateSyncLiveCursor) return;
  const seq = Number(event?.sync_seq || 0);
  if (!seq) return;
  const current = Number(localStorage.getItem(PRIVATE_SYNC_SEQ_KEY) || 0);
  if (seq > current) localStorage.setItem(PRIVATE_SYNC_SEQ_KEY, String(seq));
}

function markPrivateSyncGap() {
  privateSyncLiveCursor = false;
  privateSyncGapGeneration++;
}

// 补一轮；返回 true 表示缺口已补完。已补上的事件照常记进游标，没补完的留给下次恢复。
async function replayPrivateSyncOnce() {
  let after = Number(localStorage.getItem(PRIVATE_SYNC_SEQ_KEY) || 0);
  for (let batch = 0; batch < 20; batch++) {
    const result = await api('GET', `/api/sync/changes?after=${after}&limit=200`, null, { timeoutMs: 10000 });
    if (result?.reset_required) {
      // 没打开会话时无需重读；打开了就必须重读成功才算补完。
      if (currentConvId && !await refreshCurrentConversationFromServer()) return false;
      const latest = Number(result.latest_seq || 0);
      localStorage.setItem(PRIVATE_SYNC_SEQ_KEY, String(latest));
      return true;
    }
    const events = Array.isArray(result?.events) ? result.events : [];
    events.forEach(event => {
      // Replayed sync_event messages share the live event shape and dedupe by ID.
      handleSync(event);
      rememberPrivateSyncSeq(event);
      after = Math.max(after, Number(event.sync_seq || 0));
    });
    if (!result?.has_more || !events.length) return true;
  }
  return false;
}

async function reconcilePrivateSync() {
  if (privateSyncReplayPromise) {
    // 进行中的这次补读可能早于刚发生的断线，结束后再补一次。
    privateSyncReplayAgain = true;
    return privateSyncReplayPromise;
  }
  privateSyncReplayPromise = (async () => {
    do {
      privateSyncReplayAgain = false;
      const generation = privateSyncGapGeneration;
      let complete = false;
      // 这一轮失败只结束这一轮；期间登记过的再补一次照样执行。
      try { complete = await replayPrivateSyncOnce(); }
      catch (e) { console.warn('[chat sync] reconcile failed:', e); }
      if (complete && generation === privateSyncGapGeneration && ws?.readyState === WebSocket.OPEN) {
        privateSyncLiveCursor = true;
      }
    } while (privateSyncReplayAgain);
  })().finally(() => { privateSyncReplayPromise = null; });
  return privateSyncReplayPromise;
}

// 同一页面只保留一条连接：正在连或已连上时不再新建；提前重连会取消排队中的延时重连；
// 被替换或已关闭的旧连接，其回调一律不再碰当前状态。
let wsReconnectTimer = null;
function connectWS() {
  if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) return;
  clearTimeout(wsReconnectTimer);
  wsReconnectTimer = null;
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const socket = new WebSocket(`${proto}//${location.host}/ws`);
  ws = socket;
  // 换上新连接就意味着旧连接收不到的事件可能漏了（含旧连接还在关闭中、关闭回调被忽略的情况）。
  markPrivateSyncGap();
  socket.onopen = () => {
    if (ws !== socket) return;
    window.AionMessageNotifications?.initBaseline();
    socket.send(JSON.stringify({type:'register_client',client_id:_clientId}));
    _sendTTSState();
    reconcilePrivateSync();
    window.PersonaLabController?.syncActiveWindow?.();
    window.WindowTocUI?.refresh?.();
  };
  socket.onmessage = e => {
    if (ws !== socket) return;
    const msg = JSON.parse(e.data);
    window.AionMessageNotifications?.onLiveEvent(msg);
    if (msg.type === 'security_alert') {
      _securityAlertUi.then(ui => ui?.handleMessage(msg));
      return;
    }
    if (msg.type === 'persona_lab_notice') {
      window.dispatchEvent(new CustomEvent('aion:persona-lab-notice', { detail: msg }));
      return;
    }
    rememberPrivateSyncSeq(msg, { live: true });
    handleSync(msg);
  };
  socket.onclose = () => {
    if (ws !== socket) return;
    ws = null;
    finishPendingTTS();
    wsReconnectTimer = setTimeout(connectWS, 2000);
  };
}

function getPrivateAvatarSrc(isUser) {
  const fallback = isUser ? '/public/UserIcon.png' : '/public/AIIcon.png';
  return window.AionSkin ? window.AionSkin.getAvatar(isUser ? 'user' : 'aion_private', fallback) : fallback;
}

window.addEventListener('aion-skin-changed', () => {
  document.querySelectorAll('.msg-avatar[data-pat-target]').forEach(img => {
    const role = img.getAttribute('data-pat-target');
    if (role === 'user') img.src = getPrivateAvatarSrc(true);
    else if (role === 'aion') img.src = getPrivateAvatarSrc(false);
  });
});

function handleSync(msg) {
  if (window.aionPrivateNativeSync?.observe(msg) === false) return;
  if (['msg_created', 'msg_updated', 'msg_deleted'].includes(msg.type)) privateMessageRevision++;
  if (msg.type === 'system_log') { addSystemLog(msg.data); return; }
  if (msg.type === 'skin_changed') { window.AionSkin?.apply(msg.data, { broadcast: false }); return; }
  if (msg.type === 'rps_updated') { window.AionRps?.onUpdate(msg.data); return; }
  if (msg.type === 'cellar_updated') { window.AionCellarBar?.onUpdate(msg); return; }
  if (msg.type === 'generation_stopped') { _chatControl.remoteStop(msg.data); return; }
  if (msg.type === 'window_toc_updated' || msg.type === 'window_toc_backfill_status') { window.WindowTocUI?.onWsEvent?.(msg); return; }
  if (!_chatControl.accepts(msg)) return;
  const { type, data } = msg;

  if (type === "proactive_companionship_changed") {
    applyProactiveCompanionshipStatus(data);
    return;
  } else if (type === "hug_pillow_command") {
    window.HugPillowAI?.handleCommandEvent(data);
    return;
  } else if (type === "conv_created") {
    if (!conversations.find(c => c.id === data.id)) {
      conversations.unshift(data);
      renderConvList();
    }
  } else if (type === "conv_updated") {
    const c = conversations.find(c => c.id === data.id);
    if (c) { Object.assign(c, data); renderConvList(); }
    if (data.id === currentConvId && data.title) $("chatTitle").textContent = data.title;
    if (data.id === currentConvId && data.model && $("modelSelect")) $("modelSelect").value = data.model;
    renderModelEffort();
    if (data.id === currentConvId && typeof data.include_group_messages === "boolean" && $("includeGroupToggle")) {
      $("includeGroupToggle").checked = data.include_group_messages;
    }
    if (data.id === currentConvId && typeof data.include_peer_dm === "boolean" && $("includePeerDmToggle")) {
      $("includePeerDmToggle").checked = data.include_peer_dm;
    }
  } else if (type === "conv_deleted") {
    window.AionOfflineChat?.remove('private:' + data.id);
    conversations = conversations.filter(c => c.id !== data.id);
    renderConvList();
    if (data.id === currentConvId) {
      currentConvId = null;
      currentMessages = [];
      if (typeof privateHistoryPager !== 'undefined') privateHistoryPager.resetToLatest();
      localStorage.removeItem('aion_last_conv');
      renderMessages();
      if (typeof window !== 'undefined') window.WindowTocUI?.setScope?.('');
    }
  } else if (type === "msg_created") {
    if (data.conv_id && data.conv_id === currentConvId) {
      window.AionOfflineChat?.live('private:' + currentConvId, conversations.find(c => c.id === currentConvId)?.title, data);
    }
    window.AionRps?.onInvite(data);
    const wasServerCounted = serverMessageIds.has(data.id);
    serverMessageIds.add(data.id);
    if (data.conv_id === currentConvId) {
      // 正在流式的 AI 消息 → 用完整内容替换
      if (data.id === streamingAiId) {
        _cancelPrivateStreamingRender(data.id);
        upsertCurrentMessage(data);
        streamingAiId = null;
        renderMessages();
      }
      // 临时用户消息被真实消息替换
      else if (currentMessages.find(m => m.id === "temp_user") && data.role === "user") {
        upsertCurrentMessage(data, { replaceTempUser: true });
        renderMessages();
      }
      // 其他端发来的新消息（含 Core 主动发言 / 语音唤醒）
      else if (!currentMessages.find(m => m.id === data.id)) {
        if (sending || typeof privateHistoryPager === 'undefined' || !privateHistoryPager?.onLiveMessageWhileInHistory()) {
          upsertCurrentMessage(data);
          // CAM_CHECK 响应到达：收到 assistant 消息时关闭「正在查看监控」提示
          if (data.role === 'assistant' && camCheckMsgId) dismissCamCheckIndicator();
          if (data.role === 'assistant' && poiSearchMsgId) dismissPoiSearchIndicator();
          if (data.role === 'assistant' && activityCheckMsgId) dismissActivityCheckIndicator();
          if (data.role === 'assistant' && imageGenMsgId) dismissImageGenIndicator();
          renderMessages();
          // TTS 现在由服务端流式推送 tts_chunk，不再需要前端主动合成
          // 语音通话中但 TTS 未启用时，通知语音模块 AI 说完了
          if (data.role === 'assistant' && (voiceInCall || (typeof videoCall !== 'undefined' && videoCall.active)) && !ttsEnabled) {
            notifyVoiceAiSpeaking(false);
          }
        }
      }
      if (data.role === 'assistant') markPrivateRenderedText(data.id);
      if (typeof privateHistoryPager === 'undefined' || !privateHistoryPager.hasNewer) {
        scrollBottom();
      }
    }
    const ci = conversations.findIndex(c => c.id === data.conv_id);
    if (ci >= 0) {
      if (!wasServerCounted && conversations[ci].message_count != null) conversations[ci].message_count++;
      if (ci > 0) { const [c] = conversations.splice(ci, 1); conversations.unshift(c); }
      renderConvList();
    }
  } else if (type === "msg_updated") {
    if (data.conv_id && data.conv_id === currentConvId) {
      window.AionOfflineChat?.live('private:' + currentConvId, conversations.find(c => c.id === currentConvId)?.title, data);
    }
    if (data.conv_id === currentConvId) {
      const mi = currentMessages.findIndex(m => m.id === data.id);
      if (mi >= 0) { currentMessages[mi] = data; renderMessages(); }
    }
  } else if (type === 'kitchen_changed') {
    window.KitchenCards?.refresh();
  } else if (type === "wish_updated") {
    document.querySelectorAll('.wish-fulfill-card').forEach(card => {
      if (card.dataset.wishId === data.id) applyWishCardStatus(card, data.status || 'active');
    });
  } else if (type === "msg_deleted") {
    if (data.id && data.conv_id) window.AionOfflineChat?.remove('private:' + data.conv_id, data.id);
    if (data.conv_id === currentConvId) {
      currentMessages = currentMessages.filter(m => m.id !== data.id);
      renderMessages();
    }
    const dc = conversations.find(c => c.id === data.conv_id);
    if (dc && dc.message_count != null && dc.message_count > 0) { dc.message_count--; renderConvList(); }
  } else if (type === "file_synced") {
    if (data.conv_id === currentConvId) {
      api("GET", `/api/conversations/${currentConvId}/messages?limit=${MSG_PAGE_SIZE}`).then(msgs => {
        setCurrentMessages(msgs);
        hasMoreMessages = msgs.length >= MSG_PAGE_SIZE;
        if (typeof privateHistoryPager !== 'undefined') privateHistoryPager.resetToLatest({ fromLatestFetch: true });
        renderMessages();
      });
    }
  } else if (type === "voice_state") {
    // 远程模式下忽略后端的语音状态广播（PC sounddevice 的状态不应覆盖手机麦克风的状态）
    if (!isRemoteVoice()) updateVoiceUI(data);
  } else if (type === "cam_check") {
    // 通过 WebSocket 收到 cam_check（语音发送时前端没有 SSE 流）
    if (data.conv_id === currentConvId && !streamingAiId) {
      handleCamCheck(data.conv_id, data.model_key, data.msg_id);
    }
  } else if (type === "poi_search") {
    // 通过 WebSocket 收到 poi_search
    if (data.conv_id === currentConvId && !streamingAiId) {
      handlePoiSearch(data.categories, data.msg_id);
    }
  } else if (type === "activity_check") {
    // 通过 WebSocket 收到 activity_check（语音发送时前端没有 SSE 流）
    if (data.conv_id === currentConvId && !streamingAiId) {
      handleActivityCheck(data.conv_id, data.n, data.msg_id);
    }
  } else if (type === "debug") {
    if (data?.room_id) return;
    addSystemLog(data);
    // 通过 WebSocket 收到 debug 信息（语音发送时前端没有 SSE 流）
    if (data.msg_id && !streamingAiId) {
      msgDebugData[data.msg_id] = data;
      renderDebugBar(data.msg_id);
    }
  } else if (type === "music") {
    // 通过 WebSocket 收到音乐卡片（语音发送 / 闹铃触发 / 定时监控）
    // 忽略来自聊天室的音乐广播（聊天室有自己的播放器）
    if (data.msg_id && !streamingAiId && data.source !== "chatroom") {
      msgMusicCards[data.msg_id] = data.cards;
      renderMusicCards(data.msg_id);
      scrollBottom();
      // autoplay：闹铃/定时监控触发的音乐自动播放第一首
      if (data.autoplay && data.cards && data.cards.length) {
        playMusicOnline(data.cards[0].id);
      }
    }
  } else if (type === "image_gen_start") {
    // 通过 WebSocket 收到生图开始（语音发送时前端没有 SSE 流）
    if (data.conv_id === currentConvId && !streamingAiId) {
      handleImageGenStart(data);
    }
  } else if (type === "image_gen_done") {
    // 生图完成 → 移除占位指示器
    if (data.conv_id === currentConvId) {
      dismissImageGenIndicator();
    }
  } else if (type === "image_gen_failed") {
    // 生图失败 → 移除占位指示器
    if (data.conv_id === currentConvId) {
      dismissImageGenIndicator();
      showToast(data.error || '图片生成失败，请稍后重试');
    }
  } else if (type === "song_gen_start") {
    if (data.conv_id === currentConvId && !streamingAiId) {
      handleSongGenStart(data);
    }
  } else if (type === "song_gen_done" || type === "song_gen_failed") {
    if (data.conv_id === currentConvId) {
      dismissSongGenIndicator();
    }
  } else if (type === "schedule_alarm") {
    showAlarmPopup(data);
  } else if (type === "monitor_alert") {
    // 定时监控即将触发，播放提示音
    if (!data.phone_camera_native_capture) {
      if (window.AionTtsAudio && typeof window.AionTtsAudio.playMonitorAlert === 'function') {
        window.AionTtsAudio.playMonitorAlert();
      } else {
        const audio = new Audio('/public/AionMonitoralart.mp3');
        audio.play().catch(() => {});
      }
    }
    const body = data.origin_name
      ? `【${data.origin_name}】设定的监督：${data.content || '哨兵监控即将分析'}`
      : (data.content || '哨兵监控即将分析');
    sendSystemNotification('📷 监控提醒', body);
  } else if (type === "schedule_changed") {
    // 日程管理已拆分为独立页面
  } else if (type === "moment_new") {
    // 朋友圈动态已移至朋友圈页面，不在聊天界面展示
  } else if (type === "memory_record") {
    // 通过 WebSocket 收到记忆录入
    if (data.msg_id && !streamingAiId) {
      showMemoryRecordHint(data.msg_id, data.content);
    }
  } else if (type === "tts_chunk") {
    // 服务端流式 TTS 分段音频到达
    enqueueTTSChunk(data.msg_id, data.seq, data.url, data.created_at, data.target_client_id, data.text, data.expressive, data.parent_msg_id);
  } else if (type === "tts_cancel") {
    cancelTTSMessage(data.msg_id);
  } else if (type === "tts_done") {
    // 服务端通知该消息的所有 TTS 分段已推送完毕
    finishTTSForMsg(data.msg_id, data.created_at, data.target_client_id);
  } else if (type === "video_call_ring") {
    // AI 发起视频通话 — 定向推送到本客户端
    if (typeof videoCall !== 'undefined') videoCall.aiInitiate(data);
  } else if (type === "gift_pending") {
    // 礼物由 Home 接收和展示；未领取礼物会在 Home 恢复时补查。
  } else if (type === "wallet_update") {
    // 钱包余额变动 → 如果钱包面板打开则刷新
    if ($('walletPanelOverlay').classList.contains('show')) openWalletPanel();
  }
}

// ── 时间 ──
function fmtTime(ts) {
  const d = new Date(ts * 1000);
  const now = new Date();
  const diffMs = now - d;
  const time = String(d.getHours()).padStart(2,'0') + ':' + String(d.getMinutes()).padStart(2,'0');
  if (diffMs > 12 * 60 * 60 * 1000) {
    return d.getFullYear() + '-' + (d.getMonth()+1) + '-' + d.getDate() + ' ' + time;
  }
  return time;
}

const LEGACY_COMMAND_SYSTEM_NOTICE_RE = /^【[^】]+】(?:设定了|取消了)/;

function systemNoticeAfterMsgId(m) {
  if (!m || m.role !== "system" || !Array.isArray(m.attachments)) return "";
  const marker = m.attachments.find(a => a && typeof a === "object" && a.type === "system_notice_order" && a.after_msg_id);
  return marker ? String(marker.after_msg_id) : "";
}

function systemNoticeBeforeMsgId(m, nextMessage = null) {
  if (!m || m.role !== "system") return "";
  const marker = Array.isArray(m.attachments)
    ? m.attachments.find(a => a && typeof a === "object" && a.type === "system_notice_order" && a.before_msg_id)
    : null;
  if (marker) return String(marker.before_msg_id);
  if (/查看了监控(?:画面)?/.test((m.content || "").trim()) && nextMessage?.role === "assistant") {
    return String(nextMessage.id || "");
  }
  return "";
}

function isLegacyCommandSystemNotice(m) {
  if (!m || m.role !== "system" || systemNoticeAfterMsgId(m)) return false;
  return LEGACY_COMMAND_SYSTEM_NOTICE_RE.test((m.content || "").trim());
}

function previousDisplayRole(messages, idx) {
  for (let i = idx - 1; i >= 0; i--) {
    const role = messages[i]?.role;
    if (role && !["system", "cam_user", "cam_log", "cam_trigger"].includes(role)) return role;
  }
  return "";
}

function messagesForDisplay(messages) {
  const out = [];
  const pendingById = new Map();
  let pendingLegacyNotices = [];
  const list = _dedupeMessagesById(messages || []);
  const indexById = new Map(list.map((m, idx) => [m?.id, idx]));
  // 流式正文会被下一帧替换；等消息定稿再把拍拍嵌进去。
  const inlinePats = window.AionPat?.collectInlineNotices(
    list, m => m?.role === 'assistant' && m.id !== streamingAiId,
  ) || {
    bySourceId: new Map(), noticeIds: new Set(),
  };

  function appendPendingFor(id) {
    const pending = pendingById.get(id);
    if (pending?.length) {
      out.push(...pending);
      pendingById.delete(id);
    }
    if (pendingLegacyNotices.length) {
      out.push(...pendingLegacyNotices);
      pendingLegacyNotices = [];
    }
  }

  for (let idx = 0; idx < list.length; idx++) {
    const m = list[idx];
    if (m?.id && inlinePats.noticeIds.has(String(m.id))) continue;
    const afterMsgId = systemNoticeAfterMsgId(m);
    if (afterMsgId && indexById.has(afterMsgId) && idx < indexById.get(afterMsgId)) {
      if (!pendingById.has(afterMsgId)) pendingById.set(afterMsgId, []);
      pendingById.get(afterMsgId).push(m);
      continue;
    }

    if (isLegacyCommandSystemNotice(m) && previousDisplayRole(list, idx) !== "assistant") {
      pendingLegacyNotices.push(m);
      continue;
    }

    if (pendingLegacyNotices.length && m?.role !== "assistant") {
      out.push(...pendingLegacyNotices);
      pendingLegacyNotices = [];
    }
    const notices = m?.id ? inlinePats.bySourceId.get(String(m.id)) : null;
    out.push(notices?.length ? {...m, _inlinePatNotices: notices} : m);
    if (m?.role === "assistant") appendPendingFor(m.id);
  }
  if (pendingLegacyNotices.length) out.push(...pendingLegacyNotices);
  for (const pending of pendingById.values()) out.push(...pending);
  return out;
}

function formatPrivateSystemNoticeContent(content) {
  const text = String(content ?? '');
  const aiName = String((worldBook && worldBook.ai_name) || 'AI').trim();
  if (!aiName) return text;

  const prefixMatch = text.match(/^(\s*(?:(?:⏰|📅|👀|📷)\uFE0F?\s*)?)/u);
  const prefix = prefixMatch ? prefixMatch[1] : '';
  const rest = text.slice(prefix.length);
  if (rest.startsWith(`【${aiName}】`)) return text;
  if (!rest.startsWith(aiName)) return text;

  const nextChar = rest.slice(aiName.length, aiName.length + 1);
  if (nextChar && /[A-Za-z0-9_]/.test(nextChar)) return text;
  return `${prefix}【${aiName}】${rest.slice(aiName.length)}`;
}

// ── 渲染 ──
function renderModelSelect() {
  const visibleModels = models
    .filter(m => !DEPRECATED_MODEL_PROVIDERS.has(m.provider))
    .slice()
    .sort((a, b) => Number(b.provider === 'siwc') - Number(a.provider === 'siwc'));
  $("modelSelect").innerHTML = visibleModels.map(m =>
    `<option value="${m.key}">${m.key}</option>`
  ).join("");
}

function renderConvList() {
  if (typeof window !== 'undefined') window.WindowTocUI?.setListCount?.(conversations.length);
  const unreadIds = window.AionMessageNotifications?.getUnreadScopes?.('chat') || new Set();
  const unreadCount = conversations.filter(c => unreadIds.has(c.id)).length;
  const hasOtherUnread = conversations.some(c => unreadIds.has(c.id) && c.id !== currentConvId);
  const toggleBtn = document.getElementById('sidebarToggle');
  if (toggleBtn) {
    toggleBtn.classList.toggle('has-unread', hasOtherUnread);
    toggleBtn.setAttribute('aria-label', hasOtherUnread ? '展开会话列表（有未读对话）' : '展开会话列表');
  }
  const unreadBarHtml = unreadCount > 0
    ? `<div class="sidebar-unread-bar" role="status"><span class="sidebar-unread-bar-label"><span class="scope-unread-dot" aria-hidden="true"></span><span>${unreadCount} 个未读对话</span></span><button type="button" class="sidebar-unread-clear" onclick="markAllPrivateChatsRead(this)">全部已读</button></div>`
    : '';
  $("convList").innerHTML = unreadBarHtml + conversations.map(c => {
    const count = c.message_count != null ? c.message_count : '';
    const isUnread = unreadIds.has(c.id);
    return `
    <div class="conv-item ${c.id === currentConvId ? 'active' : ''}${isUnread ? ' has-unread' : ''}" data-conv-id="${escHtml(c.id)}"${isUnread ? ' data-unread="1"' : ''} onclick="selectConv('${c.id}')">
      ${isUnread ? '<span class="scope-unread-dot" aria-hidden="true"></span>' : ''}
      <span class="title">${escHtml(c.title)}</span>
      ${count !== '' ? `<span class="conv-count">${count}</span>` : ''}
      <button class="rename-btn" onclick="event.stopPropagation(); renameConv('${c.id}')" title="重命名">✎</button>
      <button class="del-btn" onclick="event.stopPropagation(); delConv('${c.id}')" title="删除">✕</button>
    </div>`;
  }).join("");
}

async function markAllPrivateChatsRead(btn) {
  if (btn) {
    btn.disabled = true;
    btn.textContent = '处理中…';
  }
  try {
    await window.AionMessageNotifications?.markAllRead?.('chat');
    renderConvList();
    if (typeof showToast === 'function') showToast('已将全部私聊标为已读');
  } finally {
    if (btn && btn.isConnected) {
      btn.disabled = false;
      btn.textContent = '全部已读';
    }
  }
}

function privateSystemMessageHTML(m, nextMessage = null) {
  const pat = window.AionPat?.isPat(m);
  const aionAction = pat && m.attachments.some(item => item?.type === 'pat' && item.actor === 'aion');
  const loungeStatus = window.LoungeVisitUI && window.LoungeVisitUI.isStatusMessage(m);
  const futureLetterNotice = window.SystemNoticeUI && window.SystemNoticeUI.isFutureLetterNotice?.(m);
  const futureLetterCard = window.SystemNoticeUI && window.SystemNoticeUI.isFutureLetterCard?.(m);
  const afterMsgId = systemNoticeAfterMsgId(m);
  const beforeMsgId = systemNoticeBeforeMsgId(m, nextMessage);
  const afterAttr = afterMsgId ? ` data-after-msg-id="${escHtml(afterMsgId)}"` : "";
  const beforeAttr = beforeMsgId ? ` data-before-msg-id="${escHtml(beforeMsgId)}"` : "";
  const displayContent = formatPrivateSystemNoticeContent(m.content);
  const snapshotHtml = window.MonitorCameraSnapshot
    ? window.MonitorCameraSnapshot.renderMonitorCameraSnapshot(
        m.attachments,
        {
          escapeHtml: escHtml,
          imageAttrs: imageInteractionAttrs(),
          compact: true,
          summaryText: displayContent,
        },
      )
    : "";
  const contentHtml = window.AionRps?.inviteHTML(m) || (pat ? `<span class="pat-text${aionAction ? ' pat-aion-text' : ''}">${escHtml(m.content || '')}</span>` : snapshotHtml || (window.SystemNoticeUI
    ? window.SystemNoticeUI.renderSystemNoticeContent(displayContent, {escapeHtml: escHtml, attachments: m.attachments})
    : `<span class="system-notice-text">${escHtml(displayContent)}</span>`));
  return `
  <div class="msg-row system${window.AionRps?.isUserInvite(m) ? ' rps-user-invite' : ''}${pat ? ' pat-notice' : ''}${loungeStatus ? ' lounge-visit-status-line' : ''}${futureLetterNotice ? ' future-letter-notice' : ''}${futureLetterCard ? ' future-letter-notice future-letter-card-notice' : ''}" id="m_${m.id}" data-msg-id="${m.id}" tabindex="0" onclick="this.focus()"${afterAttr}${beforeAttr}>
    <div class="system-notice">
      <span class="system-notice-marker" aria-hidden="true">&gt;</span>
      ${contentHtml}
      <button class="msg-dots system-dots" onclick="event.stopPropagation();toggleMsgMenu('${m.id}')">&#8943;</button>
      <div class="msg-menu" id="menu_${m.id}">
        <button onclick="delMsg('${m.id}');closeMsgMenus()">删除</button>
      </div>
    </div>
    ${window.TaobaoCards ? window.TaobaoCards.render(m.attachments, {returnTo: '/chat?conv=' + encodeURIComponent(m.conv_id || currentConvId)}) : ''}
  </div>`;
}

const PRIVATE_MESSAGE_SPECIAL_TOKEN_RE = /(\[\[image:\S+?\]\]|\[转账(?:给[^：:]+?)?[：:]\s*-?\d+(?:\.\d+)?\s*元\])/g;

function privateMarkdownMessageHtml(value, isUser) {
  if (!isUser && window.CompositionCards) value = window.CompositionCards.stripCommands(value);
  if (!isUser && window.AionRps) value = window.AionRps.stripCommands(value);
  if (!isUser && window.AionCellarBar) value = window.AionCellarBar.stripCommands(value);
  const source = String(value || '').trim();
  const renderMarkdown = window.ChatroomMarkdown && window.ChatroomMarkdown.render
    ? input => window.ChatroomMarkdown.render(input, { indentLineBreaks: !isUser })
    : input => `<p>${formatMsg(input)}</p>`;
  let cursor = 0;
  let html = '';
  let match;
  PRIVATE_MESSAGE_SPECIAL_TOKEN_RE.lastIndex = 0;
  while ((match = PRIVATE_MESSAGE_SPECIAL_TOKEN_RE.exec(source)) !== null) {
    if (match.index > cursor) html += renderMarkdown(source.slice(cursor, match.index));
    html += formatMsg(match[0]);
    cursor = PRIVATE_MESSAGE_SPECIAL_TOKEN_RE.lastIndex;
  }
  if (cursor < source.length) html += renderMarkdown(source.slice(cursor));
  return html || renderMarkdown(source);
}

function privateMessageContentItems(value, isUser = false) {
  const text = String(value || '');
  const items = [];
  const monologueRe = /[\[【]心里嘀咕[：:]\s*([^\]】]+?)[\]】]/g;
  const parts = window.ChatroomMarkdown?.splitUserBubbleParts
    ? window.ChatroomMarkdown.splitUserBubbleParts(text)
    : text.split(/\n+/).map(part => part.trim()).filter(Boolean);
  for (const part of parts) {
    let cursor = 0;
    let match;
    monologueRe.lastIndex = 0;
    while ((match = monologueRe.exec(part)) !== null) {
      const before = part.slice(cursor, match.index).trim();
      if (before) items.push({ type: 'message', text: before });
      const thought = String(match[1] || '').trim();
      if (thought) items.push({ type: 'monologue', text: thought });
      cursor = monologueRe.lastIndex;
    }
    const tail = part.slice(cursor).trim();
    if (tail) items.push({ type: 'message', text: tail });
  }
  return items;
}

function privateMessageContentItemsWithInlinePats(value, isUser, notices, attachments) {
  if (isUser) {
    return privateMessageContentItems(value, isUser);
  }
  const items = [];
  const parts = window.KitchenCards?.contentParts(value,notices,attachments)
    || window.AionPat?.interleaveContent(value,notices) || [{type:'text',text:value}];
  for (const part of parts) {
    if (part.type === 'kitchen_lookup') items.push(part);
    else if (part.type === 'notice') items.push({type: 'pat_notice', message: part.message});
    else items.push(...privateMessageContentItems(part.text, isUser));
  }
  return items;
}

function renderPrivateMessageHTML(m) {
  const isUser = m.role === 'user';
  const isAssistant = m.role === 'assistant';
  const roleLabel = isUser ? (worldBook.user_name || '你') : (worldBook.ai_name || 'AI');
  const time = m.created_at ? fmtTime(m.created_at) : '';
  const starLabel = m.starred ? '取消星标' : '⭐ 星标';
  const actionsHtml = `${isUser ? `<button onclick="editMsg('${m.id}');closeMsgMenus()">编辑</button>` : `<button onclick="editAiMsg('${m.id}');closeMsgMenus()">编辑</button><button onclick="regenerateMsg('${m.id}');closeMsgMenus()">重新生成</button>`}<button onclick="timeTravelPrivateMsg('${m.id}');closeMsgMenus()">回到这里</button><button onclick="branchPrivateMsg('${m.id}');closeMsgMenus()">分支聊天</button><button onclick="delMsg('${m.id}');closeMsgMenus()">删除</button><button onclick="copyMsg('${m.id}');closeMsgMenus()">复制</button><button onclick="toggleStar('${m.id}');closeMsgMenus()">${starLabel}</button>`;
  const starBadge = m.starred ? '<span class="msg-star-badge">✨</span>' : '';
  const dotsLeft = isUser ? `<button class="msg-dots" onclick="event.stopPropagation();toggleMsgMenu('${m.id}')">&#8943;</button>` : '';
  const dotsRight = !isUser ? `<button class="msg-dots" onclick="event.stopPropagation();toggleMsgMenu('${m.id}')">&#8943;</button>` : '';
  const feedbackHtml = isAssistant ? `<span class="msg-feedback-actions">
    <button class="msg-feedback-btn ${m.ai_feedback_rating === 'like' ? 'active' : ''}" onclick="openMsgFeedback(event,'${m.id}','like')" title="喜欢这条回复">👍</button>
    <button class="msg-feedback-btn ${m.ai_feedback_rating === 'dislike' ? 'active' : ''}" onclick="openMsgFeedback(event,'${m.id}','dislike')" title="不喜欢这条回复">👎</button>
  </span>` : '';
  const reasoningHtml = isAssistant && m.reasoning_content?.trim()
    ? `<button type="button" class="msg-feedback-btn msg-reasoning-btn" onclick="openMsgReasoning(event,'${m.id}')" title="查看思考过程" aria-label="查看思考过程">💭</button>`
    : '';
  const messageAttachments = withWishFallbackAttachments(m);
  const bandVibrationHtml = renderBandVibrationNote(messageAttachments);
  const rawContent = isUser ? (m.content || '') : (m.content || '').replace(/<meta>[\s\S]*?<\/meta>/g, '').trim();
  const inlineToy = !isUser && window.SystemNoticeUI?.splitInlineToyCommands?.(rawContent);
  const contentForDisplay = stripWishFulfillmentMarker(inlineToy ? inlineToy.content : rawContent);
  const displayContentWithMarginalia = (window.XhsShareCard?.displayText?.(contentForDisplay, messageAttachments) ?? contentForDisplay).trim();
  const marginalia = !isUser && window.ChatMarginalia?.extract
    ? window.ChatMarginalia.extract(displayContentWithMarginalia)
    : { text: displayContentWithMarginalia, note: '' };
  const displayContent = marginalia.text;
  const marginaliaNote = marginalia.note;
  const hasVoiceAtt = messageAttachments.some(a => typeof a === 'object' && (a.type === 'voice' || a.type === 'video_clip'));
  const hasWishFulfillmentAtt = messageAttachments.some(a => typeof a === 'object' && a.type === 'wish_fulfillment');
  const hasStandaloneCard = messageAttachments.some(a => typeof a === 'object' && (a.type === 'date_summary' || a.type === 'lounge_visit_report'));
  const isEmptyMessage = !displayContent && !marginaliaNote && messageAttachments.length === 0 && !m._inlinePatNotices?.length;
  const items = privateMessageContentItemsWithInlinePats(displayContent, isUser, m._inlinePatNotices, messageAttachments);
  const textHtml = items.map(item => item.type === 'kitchen_lookup'
    ? window.KitchenCards.lookupHTML(item.lookup,roleLabel)
    : item.type === 'pat_notice'
    ? privateSystemMessageHTML(item.message)
    : item.type === 'monologue'
      ? `<div class="inner-monologue-line"><div class="inner-monologue-content markdown-body">${privateMarkdownMessageHtml(item.text, isUser)}</div></div>`
      : `<div class="${isUser ? 'msg-bubble' : 'private-ai-message-content'} markdown-body">${privateMarkdownMessageHtml(item.text, isUser)}</div>`
  ).join('');
  let contentHtml = textHtml;
  if (hasStandaloneCard || (hasVoiceAtt && !displayContent && !hasWishFulfillmentAtt)) {
    const patHtml = items.filter(item => item.type === 'pat_notice').map(item => privateSystemMessageHTML(item.message)).join('');
    contentHtml = `<div class="private-message-attachments${hasStandaloneCard ? ' date-summary-bubbles' : ''}">${renderAttachments(messageAttachments)}</div>${patHtml}`;
  } else if (hasWishFulfillmentAtt) {
    contentHtml = `<div class="private-message-attachments wish-card-bubbles">${renderAttachments(messageAttachments)}${isUser ? '' : textHtml}</div>`;
  } else {
    contentHtml += renderAttachments(messageAttachments);
  }
  if (isEmptyMessage) contentHtml = `<div class="${isUser ? 'msg-bubble ' : 'private-ai-message-content '}empty-msg-bubble"></div>`;
  if (inlineToy?.noticeHtml) contentHtml += `<div class="system-notice">${inlineToy.noticeHtml}</div>`;
  const defaultAvatar = isUser ? '/public/UserIcon.png' : '/public/AIIcon.png';
  const avatarSrc = (typeof window !== 'undefined' && window.AionSkin)
    ? window.AionSkin.getAvatar(isUser ? 'user' : 'aion_private', defaultAvatar)
    : defaultAvatar;
  const ttsBtn = !isUser ? `<button class="tts-replay-btn" onclick="replayTTS('${m.id}')" title="重听语音">🔊</button>` : '';
  const roleRow = `<div class="msg-role-row">${dotsLeft}<span class="msg-role-name">${escHtml(roleLabel)}</span>${reasoningHtml}<span class="msg-time">${time}</span>${dotsRight}${feedbackHtml}${ttsBtn}${starBadge}<div class="msg-menu" id="menu_${m.id}">${actionsHtml}</div></div>`;
  const avatar = `<div class="msg-avatar-col"><img class="msg-avatar" src="${avatarSrc}" alt="" data-pat-target="${isUser ? 'user' : 'aion'}" role="button" tabindex="0" title="双击拍拍" aria-label="双击拍拍" draggable="false"></div>`;
  const header = isUser ? `${roleRow}${avatar}` : `${avatar}${roleRow}`;
  const flowHtml = `<div class="private-message-flow">${contentHtml}</div>`;
  const bodyFlowHtml = marginaliaNote && window.ChatMarginalia?.wrapHtml
    ? window.ChatMarginalia.wrapHtml(flowHtml, marginaliaNote, { msgId: m.id })
    : flowHtml;
  return `
  <div class="msg-row ${m.role}${isEmptyMessage ? ' empty-message' : ''}" id="m_${m.id}" data-msg-id="${m.id}" tabindex="0" onclick="MessageRowFocus.focusRowFromClick(event, this)">
    <div class="private-message-unit ${isUser ? 'user-message-unit' : 'assistant-message-unit'}">
      <div class="private-message-header${isUser ? ' user-message-header' : ''}">${header}</div>
      <div class="msg-body">${bodyFlowHtml}${bandVibrationHtml}</div>
    </div>
  </div>`;
}

function updatePrivateStreamingMessage(messageId, display) {
  const flow = document.querySelector(`#m_${messageId} .private-message-flow`);
  if (!flow) return;
  const message = currentMessages.find(m => m.id === messageId);
  const visibleDisplay = window.ChatMarginalia?.stripStreaming
    ? window.ChatMarginalia.stripStreaming(display)
    : display;
  const items = privateMessageContentItemsWithInlinePats(visibleDisplay,false,[],message?.attachments);
  flow.innerHTML = items.map(item => item.type === 'kitchen_lookup'
    ? window.KitchenCards.lookupHTML(item.lookup,worldBook.ai_name)
    : item.type === 'monologue'
    ? `<div class="inner-monologue-line"><div class="inner-monologue-content markdown-body">${privateMarkdownMessageHtml(item.text, false)}</div></div>`
    : `<div class="private-ai-message-content markdown-body">${privateMarkdownMessageHtml(item.text, false)}</div>`
  ).join('');
}

let _privateStreamRenderRaf = 0;
let _privateStreamRenderPending = null;
let _privateStreamRenderUseTimeout = false;

function markPrivateRenderedText(msgId) {
  const generation = _chatControl.active;
  if (generation?.target !== currentConvId || !Number.isFinite(generation?.sentAt)
      || !generation.messageIds.has(msgId) || generation.timing.renderedTextIds?.has(msgId)) return;
  const text = document.getElementById(`m_${msgId}`)
    ?.querySelector('.private-ai-message-content')?.textContent?.trim();
  if (!text || text === '...') return;
  (generation.timing.renderedTextIds ??= new Set()).add(msgId);
  const renderedAt = performance.now();
  console.info('[reply-timing] private-text ' + JSON.stringify({
    message_id: msgId,
    rendered_at_ms: Math.round(renderedAt),
    send_to_render_ms: Math.round(renderedAt - generation.sentAt),
  }));
}

function _stripPrivateStreamingTags(aiContent) {
  return String(aiContent || '').replace(/\[(?:SVAKOM|ANKNI):[^\]]*(?:\]|$)/gi, '').replace(/\[CAM_CHECK\]/g, '').replace(/\[POI_SEARCH:[^\]]*\]/g, '').replace(/\[MUSIC:[^\]]*\]/g, '').replace(/\[ALARM:[^\]]*\]/g, '').replace(/\[REMINDER:[^\]]*\]/g, '').replace(/\[Monitor:[^\]]*\]/g, '').replace(/\[SCHEDULE_DEL:[^\]]*\]/g, '').replace(/\[SCHEDULE_LIST\]/g, '').replace(/\[NEXT_CHAT:[^\]]*\]/gi, '').replace(/\[TOY:[^\]]*\]/g, '').replace(/\[HEART:[^\]]*\]/g, '').replace(/\[MEMORY:[^\]]*\]/g, '').replace(/\[查看动态:\d+\]/g, '').replace(/\[视频电话\]/g, '').replace(/\[SELFIE:\s*[^\]]*\]/g, '').replace(/\[DRAW:\s*[^\]]*\]/g, '').replace(/\[SONG\][\s\S]*?\[\/SONG\]/gi, '').replace(/<meta>[\s\S]*?<\/meta>/g, '').replace(/\s*<autonomy_state>[\s\S]*$/gi, '').trim();
}

function _cancelPrivateStreamingRender(msgId) {
  if (msgId && _privateStreamRenderPending && _privateStreamRenderPending.msgId !== msgId) {
    return;
  }
  if (_privateStreamRenderRaf) {
    if (_privateStreamRenderUseTimeout) clearTimeout(_privateStreamRenderRaf);
    else if (typeof cancelAnimationFrame === 'function') cancelAnimationFrame(_privateStreamRenderRaf);
    _privateStreamRenderRaf = 0;
    _privateStreamRenderUseTimeout = false;
  }
  _privateStreamRenderPending = null;
}

function _applyPrivateStreamingRender(msgId, rawContent) {
  if (!msgId || streamingAiId !== msgId || serverMessageIds.has(msgId)) return;
  const display = _stripPrivateStreamingTags(rawContent);
  const mi = currentMessages.findIndex(m => m.id === msgId);
  if (mi >= 0) currentMessages[mi].content = display;
  if (document.getElementById(`m_${msgId}`)) {
    updatePrivateStreamingMessage(msgId, display);
    if (display) markPrivateRenderedText(msgId);
  }
  scrollBottom();
}

function _schedulePrivateStreamingRender(msgId, rawContent) {
  if (!msgId) return;
  _privateStreamRenderPending = { msgId, rawContent };
  if (_privateStreamRenderRaf) return;
  const run = () => {
    _privateStreamRenderRaf = 0;
    _privateStreamRenderUseTimeout = false;
    const pending = _privateStreamRenderPending;
    _privateStreamRenderPending = null;
    if (pending) {
      _applyPrivateStreamingRender(pending.msgId, pending.rawContent);
    }
  };
  if (typeof requestAnimationFrame === 'function') {
    _privateStreamRenderUseTimeout = false;
    _privateStreamRenderRaf = requestAnimationFrame(run);
  } else {
    _privateStreamRenderUseTimeout = true;
    _privateStreamRenderRaf = setTimeout(run, 16);
  }
}

function _flushPrivateStreamingRender(msgId, rawContent) {
  const pending = _privateStreamRenderPending;
  _cancelPrivateStreamingRender();
  if (msgId !== undefined && rawContent !== undefined) {
    _applyPrivateStreamingRender(msgId, rawContent);
  } else if (pending) {
    _applyPrivateStreamingRender(pending.msgId, pending.rawContent);
  }
}

function renderMessages() {
  const el = $("messages");
  const restoreEditors = window.AIMessageEditor?.preserve(el);
  const previousScrollTop = el.scrollTop;

  if (!currentConvId) {
    el.innerHTML = '<div class="empty-state" style="display:flex"><div class="icon">💬</div><div class="hint">选择或创建一个对话开始聊天</div></div>';
    if (typeof privateHistoryPager !== 'undefined') privateHistoryPager.updateButton();
    return;
  }

  if (currentMessages.length === 0) {
    el.innerHTML = '<div class="empty-state" style="display:flex"><div class="icon">✨</div><div class="hint">发送第一条消息开始对话</div></div>';
    if (typeof privateHistoryPager !== 'undefined') privateHistoryPager.updateButton();
    return;
  }

  const loadMoreBtn = hasMoreMessages ? '<div class="load-more-bar" onclick="loadOlderMessages()">⬆ 加载更早的消息</div>' : '';
  const loadNewerBtn = typeof privateHistoryPager !== 'undefined' ? privateHistoryPager.getNewerBarHtml() : '';
  const displayMessages = messagesForDisplay(currentMessages);
  el.innerHTML = loadMoreBtn + displayMessages.map((m, index) => {
    const isUser = m.role === "user";

    // 隐藏监控相关消息（日志已独立存储）
    if (m.role === "cam_user" || m.role === "cam_log" || m.role === "cam_trigger") {
      return '';
    }

    // 系统提示消息
    if (m.role === "system") {
      return privateSystemMessageHTML(m, displayMessages[index + 1]);
    }

    return renderPrivateMessageHTML(m);
  }).join("") + loadNewerBtn;
  // 恢复音乐卡片
  if (privateTypingStatus && privateTypingStatus.id === streamingAiId) {
    _updateTypingStatus(privateTypingStatus.id, privateTypingStatus.text);
  }
  for (const mid of Object.keys(msgMusicCards)) {
    renderMusicCards(mid);
  }
  // 恢复 [CAM_CHECK] 加载指示器
  if (camCheckMsgId) {
    const row = document.getElementById('m_' + camCheckMsgId);
    if (row && !row.querySelector('.cam-check-indicator')) {
      const aiName = worldBook.ai_name || 'AI';
      const indicator = document.createElement('div');
      indicator.className = 'cam-check-indicator';
      indicator.id = 'cam_check_loading';
      indicator.innerHTML = `\uD83D\uDCF7 ${escHtml(aiName)} \u6B63\u5728\u67E5\u770B\u76D1\u63A7<span class="cam-dots"><span></span><span></span><span></span></span>`;
      const msgBody = row.querySelector('.msg-body');
      (msgBody || row).appendChild(indicator);
    }
  }
  // 恢复 [POI_SEARCH] 加载指示器
  if (poiSearchMsgId) {
    const row = document.getElementById('m_' + poiSearchMsgId);
    if (row && !row.querySelector('.poi-search-indicator')) {
      const aiName = worldBook.ai_name || 'AI';
      const catText = (poiSearchCategories || []).join('\u3001');
      const indicator = document.createElement('div');
      indicator.className = 'poi-search-indicator';
      indicator.id = 'poi_search_loading';
      indicator.innerHTML = `\uD83D\uDCCD ${escHtml(aiName)} \u6B63\u5728\u641C\u7D22\u9644\u8FD1${escHtml(catText)}<span class="poi-dots"><span></span><span></span><span></span></span>`;
      const msgBody = row.querySelector('.msg-body');
      (msgBody || row).appendChild(indicator);
    }
  }
  // 恢复 [查看动态] 加载指示器
  if (activityCheckMsgId) {
    const row = document.getElementById('m_' + activityCheckMsgId);
    if (row && !row.querySelector('.activity-check-indicator')) {
      const aiName = worldBook.ai_name || 'AI';
      const minutes = (activityCheckN || 6) * 10;
      const indicator = document.createElement('div');
      indicator.className = 'activity-check-indicator';
      indicator.id = 'activity_check_loading';
      indicator.innerHTML = `📊 ${escHtml(aiName)} 正在查看过去${minutes}分钟的动态<span class="activity-dots"><span></span><span></span><span></span></span>`;
      const msgBody = row.querySelector('.msg-body');
      (msgBody || row).appendChild(indicator);
    }
  }
  // 恢复 [SELFIE/DRAW] 生图加载指示器
  if (imageGenMsgId) {
    const row = document.getElementById('m_' + imageGenMsgId);
    if (row && !row.querySelector('.image-gen-indicator')) {
      const aiName = worldBook.ai_name || 'AI';
      const indicator = document.createElement('div');
      indicator.className = 'image-gen-indicator';
      indicator.id = 'image_gen_loading';
      indicator.innerHTML = `🎨 ${escHtml(aiName)} 正在发送图片<span class="ig-dots"><span></span><span></span><span></span></span>`;
      const msgBody = row.querySelector('.msg-body');
      (msgBody || row).appendChild(indicator);
    }
  }
  // Restore [SONG] generation indicator after message re-render.
  if (songGenMsgId) {
    const row = document.getElementById('m_' + songGenMsgId);
    if (row && !row.querySelector('.song-gen-indicator')) {
      const indicator = document.createElement('div');
      indicator.className = 'song-gen-indicator';
      indicator.id = 'song_gen_loading';
      indicator.innerHTML = `歌曲谱写中....<span class="sg-dots"><span></span><span></span><span></span></span>`;
      const msgBody = row.querySelector('.msg-body');
      (msgBody || row).appendChild(indicator);
    }
  }
  // 恢复 [HEART] 心语气泡
  for (const hwMsgId of _heartWhisperMsgIds) {
    _applyHeartHint(hwMsgId);
  }
  // 恢复 [MEMORY] 记忆录入提示
  for (const mrMsgId of _memoryRecordMsgIds) {
    _applyMemoryHint(mrMsgId);
  }
  if (restoreEditors?.()) el.scrollTop = previousScrollTop;
  else scrollBottom();
  if (typeof privateHistoryPager !== 'undefined') privateHistoryPager.updateButton();
}

let _scrollBottomRaf = 0;

function scrollBottom() {
  if (_suppressScrollBottom) return;
  const el = $("messages");
  if (!el || el.querySelector('.ai-text-editing')) return;
  if (_scrollBottomRaf) return;
  if (typeof requestAnimationFrame !== 'function') {
    el.scrollTop = el.scrollHeight;
    return;
  }
  _scrollBottomRaf = requestAnimationFrame(() => {
    _scrollBottomRaf = 0;
    if (_suppressScrollBottom) return;
    const target = $("messages");
    if (!target || target.querySelector('.ai-text-editing')) return;
    target.scrollTop = target.scrollHeight;
  });
}

function renderDebugBar(msgId) {
  // 不再在聊天气泡下方渲染，改为写入系统日志
  const d = msgDebugData[msgId];
  if (!d) return;
  addSystemLog(d);
}

function renderDebugMemories(mems) {
  if (!mems || mems.length === 0) return '<h4>🧠 召回记忆</h4><div style="color:var(--text3);font-size:12px;padding:4px 0;">本次未召回任何记忆</div>';
  const items = mems.map(m => `<div class="debug-mem-item"><span class="score">${m.score.toFixed(4)}</span><span class="type">${escHtml(m.type)}</span><span class="content">${escHtml(m.content)}</span></div>`).join('');
  return `<h4>🧠 召回记忆 (${mems.length} 条，按相似度排序)</h4>${items}`;
}

function renderDebugPrompt(msgs, count) {
  if (!msgs || msgs.length === 0) return '';
  const items = msgs.map(m => {
    const roleCls = m.role === 'user' ? 'user' : 'assistant';
    return `<div class="debug-prompt-item"><span class="debug-prompt-role ${roleCls}">[${escHtml(m.role)}]</span> <span class="debug-prompt-text">${escHtml(m.content)}</span></div>`;
  }).join('');
  return `<h4>📝 完整 Prompt (${count} 条消息)</h4><div class="debug-prompt-list">${items}</div>`;
}

function toggleDebugDetail(msgId) {
  const el = document.getElementById(`debugDetail_${msgId}`);
  if (!el) return;
  el.classList.toggle('show');
  const btn = el.previousElementSibling?.querySelector('.debug-toggle');
  if (btn) btn.textContent = el.classList.contains('show') ? '收起 ▴' : '详情 ▾';
}

// ── 系统日志 ──
var sysLogHasUnreadError = false;  // 是否有未读的错误日志
var sysLogFilter = 'all';

function _getSysLogFilterApi() {
  return typeof SysLogFilter !== 'undefined' ? SysLogFilter : null;
}

function getFilteredSystemLogs() {
  const api = _getSysLogFilterApi();
  return api ? api.filterLogs(systemLogs, sysLogFilter) : systemLogs;
}

function renderSystemLogFilters() {
  const filtersEl = $("sysLogFilters");
  const api = _getSysLogFilterApi();
  sysLogFilter = api ? api.normalizeFilter(sysLogFilter) : 'all';
  if (filtersEl && api) {
    filtersEl.innerHTML = api.renderFilterBarHtml(systemLogs, sysLogFilter, {
      handlerName: 'setSystemLogFilter',
      buttonClass: 'syslog-filter-btn',
      activeClass: 'active',
      zeroClass: 'is-zero',
      errorClass: 'is-error',
      badgeClass: 'syslog-filter-count',
    });
  }
  const copyAllBtn = $("sysLogCopyAllBtn");
  if (copyAllBtn && api) {
    const filteredCount = api.filterLogs(systemLogs, sysLogFilter).length;
    copyAllBtn.textContent = sysLogFilter === 'all' ? '复制全部' : `复制当前 (${filteredCount})`;
  }
}

function setSystemLogFilter(filterId) {
  const api = _getSysLogFilterApi();
  sysLogFilter = api ? api.normalizeFilter(filterId) : 'all';
  _cancelScheduledSystemLogRender();
  if (_isSystemLogModalOpen()) {
    sysLogRenderDirty = false;
    renderSystemLogList();
  } else {
    sysLogRenderDirty = true;
  }
}
let sysLogLoadVersion = 0;
let sysLogLocalLoaded = false;
let sysLogReadErrorKeys = null;
let sysLogRenderDirty = false;
let sysLogRenderRaf = 0;
const SYS_LOG_READ_ERRORS_KEY = 'aion_system_log_read_errors_v1';
const SYS_LOG_READ_ERRORS_LIMIT = 300;

function _systemLogErrorKey(d) {
  if (!d || typeof d !== 'object') return '';
  return String(d.log_id || d.usage?.system_log_id || d._id || (d.msg_id ? `msg:${d.msg_id}` : '') || '');
}

function _getReadSystemLogErrors() {
  if (sysLogReadErrorKeys) return sysLogReadErrorKeys;
  sysLogReadErrorKeys = new Set();
  try {
    const saved = JSON.parse(localStorage.getItem(SYS_LOG_READ_ERRORS_KEY) || '[]');
    if (Array.isArray(saved)) {
      for (const key of saved) {
        if (typeof key === 'string' && key) sysLogReadErrorKeys.add(key);
      }
    }
  } catch (_) {}
  return sysLogReadErrorKeys;
}

function _saveReadSystemLogErrors() {
  try {
    const keys = [..._getReadSystemLogErrors()].slice(-SYS_LOG_READ_ERRORS_LIMIT);
    sysLogReadErrorKeys = new Set(keys);
    localStorage.setItem(SYS_LOG_READ_ERRORS_KEY, JSON.stringify(keys));
  } catch (_) {}
}

function _isSystemLogErrorRead(d) {
  const key = _systemLogErrorKey(d);
  return !!key && _getReadSystemLogErrors().has(key);
}

function _markSystemLogErrorsRead(entries) {
  const readSet = _getReadSystemLogErrors();
  let changed = false;
  for (const d of entries || []) {
    if (!d?.has_error) continue;
    const key = _systemLogErrorKey(d);
    if (!key) continue;
    if (readSet.has(key)) {
      readSet.delete(key);
      readSet.add(key);
    } else {
      readSet.add(key);
      changed = true;
    }
  }
  if (changed) _saveReadSystemLogErrors();
}

function _isSystemLogModalOpen() {
  return !!$("sysLogModal")?.classList?.contains('show');
}

function _cancelScheduledSystemLogRender() {
  if (sysLogRenderRaf && typeof cancelAnimationFrame === 'function') {
    cancelAnimationFrame(sysLogRenderRaf);
  }
  sysLogRenderRaf = 0;
}

function _scheduleSystemLogRender() {
  if (!_isSystemLogModalOpen()) {
    sysLogRenderDirty = true;
    _cancelScheduledSystemLogRender();
    return;
  }
  if (typeof requestAnimationFrame !== 'function') {
    sysLogRenderDirty = false;
    renderSystemLogList();
    return;
  }
  sysLogRenderDirty = true;
  if (sysLogRenderRaf) return;
  sysLogRenderRaf = requestAnimationFrame(() => {
    sysLogRenderRaf = 0;
    if (!_isSystemLogModalOpen()) return;
    sysLogRenderDirty = false;
    renderSystemLogList();
  });
}

function _syncSystemLogUnreadState() {
  const hasUnread = systemLogs.some(item => item?.has_error && !_isSystemLogErrorRead(item));
  sysLogHasUnreadError = hasUnread;
  const btn = $("sysLogBtn");
  if (!btn) return;
  if (hasUnread) {
    if (!btn.classList.contains('syslog-btn-flash')) btn.classList.add('syslog-btn-flash');
  } else {
    btn.classList.remove('syslog-btn-flash');
  }
}

function saveLocalSystemLogs() {
  try {
    // Network failures cannot reach the server, so keep those on this device.
    localStorage.setItem('aion_system_log_errors_v1', JSON.stringify(systemLogs.filter(d => !d.log_id)));
  } catch (_) {}
}

function _mergeToolExecutionsList(existingList, incomingList) {
  const merged = [];
  const byId = new Map();
  for (const item of [...(Array.isArray(existingList) ? existingList : []), ...(Array.isArray(incomingList) ? incomingList : [])]) {
    if (!item || typeof item !== 'object') continue;
    const cid = item.call_id;
    if (cid && byId.has(cid)) {
      const idx = byId.get(cid);
      merged[idx] = { ...merged[idx], ...item };
    } else {
      if (cid) byId.set(cid, merged.length);
      merged.push({ ...item });
    }
  }
  return merged;
}

function _mergeSystemLogEntry(d) {
  if (!d || typeof d !== 'object' || d.room_id) return null;
  const logId = d.log_id || d.usage?.system_log_id;
  const index = systemLogs.findIndex(log => logId ? log.log_id === logId
    : (d.msg_id && log.msg_id === d.msg_id) || (d._id && log._id === d._id));
  const previous = index >= 0 ? systemLogs[index] : {};
  const startedAt = d.started_at ?? previous.started_at ?? Date.now() / 1000;
  const now = new Date(startedAt * 1000);
  const ts = now.toLocaleString('zh-CN', { hour12: false });
  const runtimeInfo = (previous.runtime_info || d.runtime_info)
    ? { ...(previous.runtime_info || {}), ...(d.runtime_info || {}) }
    : (d.runtime_info ?? previous.runtime_info);
  const generationParams = (previous.generation_params || d.generation_params)
    ? { ...(previous.generation_params || {}), ...(d.generation_params || {}) }
    : (d.generation_params ?? previous.generation_params);
  const toolExecutions = _mergeToolExecutionsList(previous.tool_executions, d.tool_executions);
  const item = { ...previous, ...d, log_id: logId || previous.log_id, started_at: startedAt,
    model_key: d.model_key || previous.model_key,
    ...(runtimeInfo !== undefined ? { runtime_info: runtimeInfo } : {}),
    ...(generationParams !== undefined ? { generation_params: generationParams } : {}),
    ...(toolExecutions.length ? { tool_executions: toolExecutions } : {}),
    _ts: ts, _id: previous._id || d._id || 'slog_' + (logId || Date.now() + '_' + Math.random().toString(36).slice(2,6)) };
  if (index >= 0) systemLogs.splice(index, 1);
  systemLogs.unshift(item);
  systemLogs.sort((a, b) => b.started_at - a.started_at);
  systemLogs = systemLogs.slice(0, 100);
  return item;
}

async function loadSystemLogs({ markRead = false } = {}) {
  if (!sysLogLocalLoaded) {
    sysLogLocalLoaded = true;
    try {
      const local = JSON.parse(localStorage.getItem('aion_system_log_errors_v1') || '[]');
      if (Array.isArray(local)) {
        for (const d of local.slice(0, 100).reverse()) {
          _mergeSystemLogEntry(d);
        }
      }
    } catch (_) {}
  }
  if (markRead || _isSystemLogModalOpen()) {
    _markSystemLogErrorsRead(systemLogs);
  }
  _syncSystemLogUnreadState();
  const version = ++sysLogLoadVersion;
  const before = new Map(systemLogs.map(d => [d._id, d]));
  try {
    const saved = await api('GET', '/api/system-logs?scope=private');
    if (version !== sysLogLoadVersion || !Array.isArray(saved)) return;
    // Preserve events arriving while the snapshot request was in flight.
    const arrived = systemLogs.filter(d => before.get(d._id) !== d);
    const localErrors = systemLogs.filter(d => !d.log_id);
    systemLogs = [];
    for (const d of [...saved].reverse()) _mergeSystemLogEntry(d);
    for (const d of [...localErrors, ...arrived].reverse()) _mergeSystemLogEntry(d);
    if (markRead || _isSystemLogModalOpen()) {
      _markSystemLogErrorsRead(systemLogs);
    }
    saveLocalSystemLogs();
    _syncSystemLogUnreadState();
    _scheduleSystemLogRender();
  } catch (e) {
    console.warn('读取系统日志失败:', e);
  }
}

function addSystemLog(d) {
  const item = _mergeSystemLogEntry(d);
  if (!item) return;
  saveLocalSystemLogs();
  if (item.has_error && _isSystemLogModalOpen()) {
    _markSystemLogErrorsRead([item]);
  }
  _syncSystemLogUnreadState();
  _scheduleSystemLogRender();
}

// 添加前端网络错误到系统日志
function addErrorToSystemLog(errorMsg, model) {
  const d = {
    type: 'debug',
    model: model || '?',
    msg_id: null,
    has_error: true,
    error_text: errorMsg,
    usage: null,
    recalled_memories: null,
    prompt_messages: null,
  };
  addSystemLog(d);
}

function handleRealtimeStreamError(msgId, errorText, modelKey, savedMessage) {
  _stopTypingAnim();
  if (msgId) {
    cancelTTSMessage(msgId);
    if (savedMessage) upsertCurrentMessage(savedMessage);
    else {
      const partial = currentMessages.find(message => message.id === msgId);
      if (partial) {
        partial.content = (partial.content === '...' ? '' : partial.content) + '\n\n[' + (errorText || '回复已停止') + ']';
        partial.attachments = (partial.attachments || []).map(a => a?.type === 'kitchen_lookup' && a.status === 'pending'
          ? {...a,status:'stopped'} : a);
      }
    }
    renderMessages();
  }
  streamingAiId = null;
  const message = errorText || '回复连接异常，可重试';
  showToast(message);
  addErrorToSystemLog(message, modelKey || $("modelSelect")?.value);
}

function _extractKiroCredits(entry) {
  const v = entry?.runtime_info?.environment?.kiro_credits;
  return typeof v === 'number' && Number.isFinite(v) && v >= 0 ? v : null;
}

function _formatKiroCredits(value) {
  return String(Number(value.toFixed(3)));
}

function _buildTokenHtml(u, entry) {
  if (u?.protocol === 'anthropic_messages') return escHtml(SysLogFilter.anthropicUsage(u));
  const credits = _extractKiroCredits(entry);
  const creditHtml = credits !== null
    ? `💳 <span class="tok-label">积分:</span><span class="tok-value">${_formatKiroCredits(credits)}</span>`
    : '';
  if (!u) return creditHtml || '🔤 token 无数据';
  const raw = u.raw;
  let parts = [];
  // 基础 token 信息（使用服务器返回的原始数据）
  if (raw) {
    // Gemini 格式
    if ('promptTokenCount' in raw) {
      const input = Number(raw.promptTokenCount || 0) || 0;
      const cached = Number(raw.cachedContentTokenCount || 0) || 0;
      parts.push(`<span class="tok-label">输入:</span><span class="tok-value">${input}</span>`);
      if (raw.thoughtsTokenCount) parts.push(`<span class="tok-label">思考:</span><span class="tok-value tok-thinking">${raw.thoughtsTokenCount}</span>`);
      if (cached) {
        const hitText = input > 0 ? ` (${Math.round(cached * 100 / input)}%)` : '';
        parts.push(`<span class="tok-label">缓存:</span><span class="tok-value tok-cached">${cached}${hitText}</span>`);
      }
      parts.push(`<span class="tok-label">输出:</span><span class="tok-value">${raw.candidatesTokenCount || 0}</span>`);
      if (raw.toolUsePromptTokenCount) parts.push(`<span class="tok-label">工具:</span><span class="tok-value">${raw.toolUsePromptTokenCount}</span>`);
      parts.push(`<span class="tok-label">总计:</span><span class="tok-value">${raw.totalTokenCount || 0}</span>`);
    }
    // SiliconFlow / OpenAI / CLI 格式
    else if (
      'prompt_tokens' in raw || 'input_tokens' in raw
      || raw.prompt_tokens_details || raw.completion_tokens_details
      || 'cached_input_tokens' in raw
    ) {
      const input = Number(raw.prompt_tokens ?? raw.input_tokens ?? u.prompt_tokens ?? 0) || 0;
      const output = Number(raw.completion_tokens ?? raw.output_tokens ?? u.completion_tokens ?? 0) || 0;
      const cached = Number(
        raw.prompt_tokens_details?.cached_tokens
        ?? raw.cached_input_tokens
        ?? raw.cache_read_input_tokens
        ?? raw.cache_read_tokens
        ?? 0
      ) || 0;
      const reasoning = Number(
        raw.completion_tokens_details?.reasoning_tokens
        ?? raw.reasoning_output_tokens
        ?? 0
      ) || 0;
      parts.push(`<span class="tok-label">输入:</span><span class="tok-value">${input}</span>`);
      if (cached) {
        const hitText = input > 0 ? ` (${Math.round(cached * 100 / input)}%)` : '';
        parts.push(`<span class="tok-label">缓存:</span><span class="tok-value tok-cached">${cached}${hitText}</span>`);
      }
      parts.push(`<span class="tok-label">输出:</span><span class="tok-value">${output}</span>`);
      if (reasoning) {
        parts.push(`<span class="tok-label">推理:</span><span class="tok-value tok-thinking">${reasoning}</span>`);
      }
      parts.push(`<span class="tok-label">总计:</span><span class="tok-value">${raw.total_tokens || u.total_tokens || input + output}</span>`);
    }
  }
  // 无 raw 数据时使用简化格式
  if (parts.length === 0) {
    parts.push(`<span class="tok-label">输入:</span><span class="tok-value">${u.prompt_tokens || 0}</span>`);
    parts.push(`<span class="tok-label">输出:</span><span class="tok-value">${u.completion_tokens || 0}</span>`);
    parts.push(`<span class="tok-label">总计:</span><span class="tok-value">${u.total_tokens || 0}</span>`);
  }
  return '🔤 ' + parts.join(' ') + (creditHtml ? ` · ${creditHtml}` : '');
}

function _buildTokenDetailHtml(u) {
  if (u?.protocol === 'anthropic_messages') return '<pre>' + escHtml(SysLogFilter.anthropicUsage(u, true)) + '</pre>';
  if (!u || !u.raw) return '';
  const raw = u.raw;
  let html = '<h4>🔤 Token 用量详情（服务器原始数据）</h4><div class="syslog-token-raw">';
  // 直接展示服务器返回的所有字段
  for (const [k, v] of Object.entries(raw)) {
    if (v === null || v === undefined) continue;
    if (typeof v === 'object') {
      html += `<div><span class="tok-label">${escHtml(k)}:</span> <span class="tok-value">${escHtml(JSON.stringify(v))}</span></div>`;
    } else {
      html += `<div><span class="tok-label">${escHtml(k)}:</span> <span class="tok-value">${v}</span></div>`;
    }
  }
  html += '</div>';
  return html;
}

function _sysEsc(v) {
  const s = v === null || v === undefined ? '' : String(v);
  return typeof escHtml === 'function' ? escHtml(s) : s;
}

function _sysJson(v) {
  if (v === null || v === undefined) return '';
  if (typeof v === 'string') return v;
  try { return JSON.stringify(v, null, 2); } catch (_) { return String(v); }
}

function _paramStatusLabel(status) {
  return ({ sent: '已发送', not_sent: '未发送', unsupported: '不支持', unavailable: '无法获取' })[status] || status || '未知';
}

function _toolMechanismLabel(mech) {
  return ({
    tool_calls: '标准 tool_calls',
    mcp: 'MCP 工具',
    text_command: '文字协议指令',
    cli_native: 'CLI 原生工具',
  })[mech] || mech || '未知机制';
}

function _buildRuntimeInfoSectionHtml(info) {
  if (!info || typeof info !== 'object') return '';
  const provider = info.provider || 'unavailable';
  const modelId = info.model_id || info.model_key || 'unavailable';
  const ver = info.model_version && info.model_version !== 'unknown'
    ? info.model_version
    : (info.system_fingerprint ? `unknown (${info.system_fingerprint})` : 'unknown');
  const rows = [
    ['服务商 (Provider)', provider],
    ['配置 Key (model_key)', info.model_key || 'unavailable'],
    ['实际模型 ID', modelId],
    ['模型版本', info.model_version === 'unknown' ? '未知 (unknown)' : (info.model_version || 'unknown')],
    ['响应模型 (response_model)', info.response_model || 'unavailable'],
    ['System Fingerprint', info.system_fingerprint || 'unavailable'],
    ['Response ID', info.response_id || 'unavailable'],
    ['接口类型 (api_interface)', info.api_interface || 'unavailable'],
    ['Endpoint', info.endpoint || 'unavailable'],
  ];
  if (info.environment && typeof info.environment === 'object') {
    rows.push(['运行环境', _sysJson(info.environment)]);
  }
  const rowsHtml = rows.map(([k, v]) =>
    `<div class="syslog-kv-row"><span class="syslog-kv-k">${_sysEsc(k)}</span><span class="syslog-kv-v">${_sysEsc(v)}</span></div>`
  ).join('');
  return `<details class="syslog-section"><summary class="syslog-section-summary">🖥️ 模型运行信息 · ${_sysEsc(provider)} / ${_sysEsc(modelId)} · 版本: ${_sysEsc(ver)}</summary><div class="syslog-section-body syslog-kv-grid">${rowsHtml}</div></details>`;
}

function _buildGenerationParamsSectionHtml(gp) {
  if (!gp || typeof gp !== 'object') return '';
  const fields = gp.fields && typeof gp.fields === 'object' ? gp.fields : {};
  const entries = Object.entries(fields);
  if (!entries.length && (!gp.actual_sent || !Object.keys(gp.actual_sent).length)) return '';
  const sentPairs = entries
    .filter(([, meta]) => meta && meta.status === 'sent')
    .map(([k, meta]) => `${k}=${typeof meta.value === 'object' ? JSON.stringify(meta.value) : meta.value}`);
  const summaryText = sentPairs.length ? sentPairs.slice(0, 4).join(', ') + (sentPairs.length > 4 ? ` 等 ${sentPairs.length} 项` : '') : '无显式发送参数';
  const rowsHtml = entries.map(([k, meta]) => {
    const st = (meta && meta.status) || 'unavailable';
    const valStr = st === 'sent'
      ? (typeof meta.value === 'object' ? JSON.stringify(meta.value) : String(meta.value))
      : _paramStatusLabel(st);
    const extra = [meta?.wire_key ? `字段:${meta.wire_key}` : '', meta?.note || ''].filter(Boolean).join(' · ');
    return `<div class="syslog-kv-row"><span class="syslog-kv-k">${_sysEsc(k)}</span><span class="syslog-kv-v"><span class="syslog-param-badge st-${_sysEsc(st)}">${_sysEsc(_paramStatusLabel(st))}</span> ${st === 'sent' ? _sysEsc(valStr) : ''}${extra ? ` <span class="syslog-note">(${_sysEsc(extra)})</span>` : ''}</span></div>`;
  }).join('');
  return `<details class="syslog-section"><summary class="syslog-section-summary">⚙️ 模型生成参数 · ${_sysEsc(summaryText)}</summary><div class="syslog-section-body syslog-kv-grid">${rowsHtml}</div></details>`;
}

function _buildToolExecutionsSectionHtml(list) {
  if (!Array.isArray(list) || !list.length) return '';
  let okCnt = 0, errCnt = 0, pendCnt = 0;
  for (const t of list) {
    if (t?.status === 'success') okCnt++;
    else if (t?.status === 'error') errCnt++;
    else pendCnt++;
  }
  const summaryStats = [`成功 ${okCnt}`, errCnt ? `失败 ${errCnt}` : '', pendCnt ? `进行中 ${pendCnt}` : ''].filter(Boolean).join(' / ');
  const cardsHtml = list.map((t, idx) => {
    const st = t?.status || 'pending';
    const stLabel = st === 'success' ? '成功' : (st === 'error' ? '失败' : '进行中');
    const seq = t?.sequence != null ? `#${t.sequence}` : `#${idx + 1}`;
    const dur = t?.duration_ms != null ? `${t.duration_ms}ms` : '-';
    const linkParts = [
      t?.call_id ? `ID:${t.call_id}` : '',
      t?.turn_id ? `轮次:${t.turn_id}` : '',
      t?.msg_id ? `消息:${t.msg_id}` : '',
      t?.round_index != null ? `第${t.round_index}轮` : '',
    ].filter(Boolean).join(' · ');
    const blocks = [];
    if (t?.raw_command) {
      blocks.push(`<div class="syslog-tool-block"><div class="syslog-tool-lbl">模型原始输出指令</div><pre class="syslog-tool-pre">${_sysEsc(t.raw_command)}</pre></div>`);
    }
    const actionLine = [t?.parsed_action ? `action=${t.parsed_action}` : '', t?.arguments !== undefined && t?.arguments !== null ? _sysJson(t.arguments) : ''].filter(Boolean).join('\n');
    if (actionLine) {
      const truncArg = t?.arguments_truncated ? `<span class="syslog-trunc-badge">已截断 · 原长 ${t.arguments_original_chars || '?'} 字符</span>` : '';
      blocks.push(`<div class="syslog-tool-block"><div class="syslog-tool-lbl">后端解析操作与参数 ${truncArg}</div><pre class="syslog-tool-pre">${_sysEsc(actionLine)}</pre></div>`);
    }
    if (t?.result !== undefined && t?.result !== null && t?.result !== '') {
      const truncRes = t?.result_truncated ? `<span class="syslog-trunc-badge">已截断 · 原长 ${t.result_original_chars || '?'} 字符</span>` : '';
      blocks.push(`<div class="syslog-tool-block"><div class="syslog-tool-lbl">实际执行结果 ${truncRes}</div><pre class="syslog-tool-pre">${_sysEsc(_sysJson(t.result))}</pre></div>`);
    }
    if (t?.error) {
      const truncErr = t?.error_truncated ? `<span class="syslog-trunc-badge">已截断 · 原长 ${t.error_original_chars || '?'} 字符</span>` : '';
      blocks.push(`<div class="syslog-tool-block error"><div class="syslog-tool-lbl">错误信息 ${truncErr}</div><pre class="syslog-tool-pre">${_sysEsc(t.error)}</pre></div>`);
    }
    return `<div class="syslog-tool-card st-${_sysEsc(st)}"><div class="syslog-tool-head"><span class="syslog-tool-seq">${_sysEsc(seq)}</span><span class="syslog-tool-mech">${_sysEsc(_toolMechanismLabel(t?.mechanism))}</span><span class="syslog-tool-name">${_sysEsc(t?.tool_name || '?')}</span><span class="syslog-tool-st st-${_sysEsc(st)}">${stLabel}</span><span class="syslog-tool-dur">${_sysEsc(dur)}</span></div>${linkParts ? `<div class="syslog-tool-meta">${_sysEsc(linkParts)}</div>` : ''}${blocks.join('')}</div>`;
  }).join('');
  return `<details class="syslog-section"><summary class="syslog-section-summary">🛠️ 工具执行记录 · ${list.length} 次（${summaryStats}）</summary><div class="syslog-section-body syslog-tool-list">${cardsHtml}</div></details>`;
}

function _formatRuntimeInfoForCopy(info, lines) {
  if (!info || typeof info !== 'object') return;
  lines.push(
    '模型运行信息:\n' +
    `  服务商: ${info.provider || 'unavailable'}\n` +
    `  model_key: ${info.model_key || 'unavailable'}\n` +
    `  model_id: ${info.model_id || 'unavailable'}\n` +
    `  model_version: ${info.model_version || 'unknown'}\n` +
    `  response_model: ${info.response_model || 'unavailable'}\n` +
    `  system_fingerprint: ${info.system_fingerprint || 'unavailable'}\n` +
    `  response_id: ${info.response_id || 'unavailable'}\n` +
    `  api_interface: ${info.api_interface || 'unavailable'}\n` +
    `  endpoint: ${info.endpoint || 'unavailable'}\n` +
    `  environment: ${JSON.stringify(info.environment || {})}`
  );
}

function _formatGenerationParamsForCopy(gp, lines) {
  if (!gp || typeof gp !== 'object') return;
  const fields = gp.fields && typeof gp.fields === 'object' ? gp.fields : {};
  const itemLines = Object.entries(fields).map(([k, meta]) => {
    const st = (meta && meta.status) || 'unavailable';
    const val = st === 'sent' ? JSON.stringify(meta.value) : _paramStatusLabel(st);
    return `  ${k}: [${st}] ${val}${meta?.note ? ` (${meta.note})` : ''}`;
  });
  if (gp.actual_sent && Object.keys(gp.actual_sent).length) {
    itemLines.push(`  actual_sent: ${JSON.stringify(gp.actual_sent)}`);
  }
  if (itemLines.length) lines.push('模型生成参数:\n' + itemLines.join('\n'));
}

function _formatToolExecutionsForCopy(list, lines) {
  if (!Array.isArray(list) || !list.length) return;
  const parts = ['工具执行记录:'];
  list.forEach((t, idx) => {
    const seq = t?.sequence != null ? t.sequence : (idx + 1);
    parts.push(`  [${seq}] (${t?.mechanism || '?'}) ${t?.tool_name || '?'} | id=${t?.call_id || '?'} | status=${t?.status || '?'} | duration_ms=${t?.duration_ms ?? 'unavailable'}${t?.turn_id ? ` | turn_id=${t.turn_id}` : ''}${t?.msg_id ? ` | msg_id=${t.msg_id}` : ''}`);
    if (t?.raw_command) parts.push(`    raw_command: ${t.raw_command}`);
    if (t?.parsed_action) parts.push(`    parsed_action: ${t.parsed_action}`);
    if (t?.arguments !== undefined && t?.arguments !== null) {
      const trunc = t?.arguments_truncated ? ` [已截断, 原长 ${t.arguments_original_chars} 字符]` : '';
      parts.push(`    arguments${trunc}: ${typeof t.arguments === 'string' ? t.arguments : JSON.stringify(t.arguments)}`);
    }
    if (t?.result !== undefined && t?.result !== null && t?.result !== '') {
      const trunc = t?.result_truncated ? ` [已截断, 原长 ${t.result_original_chars} 字符]` : '';
      parts.push(`    result${trunc}: ${typeof t.result === 'string' ? t.result : JSON.stringify(t.result)}`);
    }
    if (t?.error) {
      const trunc = t?.error_truncated ? ` [已截断, 原长 ${t.error_original_chars} 字符]` : '';
      parts.push(`    error${trunc}: ${t.error}`);
    }
  });
  lines.push(parts.join('\n'));
}

function _buildRedactionSectionHtml(d) {
  const info = d && d.redaction_info && typeof d.redaction_info === 'object' ? d.redaction_info : null;
  if (!d || (!d.redacted && !(info && info.count > 0))) return '';
  const count = (info && info.count) || 0;
  const rules = Array.isArray(info?.rules) && info.rules.length ? info.rules.join('、') : 'unknown';
  const fields = Array.isArray(info?.fields) && info.fields.length ? info.fields.join('、') : 'unknown';
  return `<details class="syslog-section"><summary class="syslog-section-summary">🔒 敏感信息已脱敏（${count} 处）</summary><div class="syslog-section-body syslog-kv-grid"><div class="syslog-kv-row"><span class="syslog-kv-k">脱敏命中规则</span><span class="syslog-kv-v">${_sysEsc(rules)}</span></div><div class="syslog-kv-row"><span class="syslog-kv-k">脱敏字段</span><span class="syslog-kv-v">${_sysEsc(fields)}</span></div></div></details>`;
}

function _buildReasoningSectionHtml(reasoning) {
  if (!reasoning || typeof reasoning !== 'string') return '';
  return `<details class="syslog-section"><summary class="syslog-section-summary">💭 思考 / 推理过程（${reasoning.length} 字符）</summary><div class="syslog-section-body"><pre class="syslog-tool-pre">${_sysEsc(reasoning)}</pre></div></details>`;
}

function _buildOutputSectionHtml(d) {
  if (!d || typeof d !== 'object') return '';
  const rawOut = typeof d.output_text === 'string' ? d.output_text : '';
  const finalOut = typeof d.final_output === 'string' ? d.final_output : '';
  const hasOutData = d.output_data !== undefined && d.output_data !== null && d.output_data !== '';
  if (!rawOut && !finalOut && !hasOutData) return '';
  const blocks = [];
  if (rawOut) {
    blocks.push(`<div class="syslog-tool-block"><div class="syslog-tool-lbl">模型原始输出 (${rawOut.length} 字符)</div><pre class="syslog-tool-pre">${_sysEsc(rawOut)}</pre></div>`);
  }
  if (finalOut && finalOut !== rawOut) {
    blocks.push(`<div class="syslog-tool-block"><div class="syslog-tool-lbl">最终呈现输出 (${finalOut.length} 字符)</div><pre class="syslog-tool-pre">${_sysEsc(finalOut)}</pre></div>`);
  }
  if (hasOutData) {
    const dataStr = _sysJson(d.output_data);
    if (dataStr && dataStr !== rawOut && dataStr !== finalOut) {
      blocks.push(`<div class="syslog-tool-block"><div class="syslog-tool-lbl">结构化输出数据</div><pre class="syslog-tool-pre">${_sysEsc(dataStr)}</pre></div>`);
    }
  }
  if (!blocks.length) return '';
  const primaryLen = (finalOut || rawOut || '').length;
  const badge = primaryLen ? `（${primaryLen} 字符）` : '';
  return `<details class="syslog-section"><summary class="syslog-section-summary">📤 模型最终输出${badge}</summary><div class="syslog-section-body">${blocks.join('')}</div></details>`;
}

function _buildSystemLogDetailHtml(d) {
  if (!d || typeof d !== 'object') return '';
  const u = d.usage;
  const isError = d.has_error;
  let detailHtml = '';
  if (isError && d.error_text) {
    detailHtml += `<div style="color:#f44336;margin-bottom:8px;word-break:break-all;">⚠️ ${escHtml(d.error_text)}</div>`;
  }
  detailHtml += _buildTokenDetailHtml(u);
  detailHtml += _buildRuntimeInfoSectionHtml(d.runtime_info);
  detailHtml += _buildGenerationParamsSectionHtml(d.generation_params);
  detailHtml += _buildToolExecutionsSectionHtml(d.tool_executions);
  detailHtml += _buildRedactionSectionHtml(d);
  if (d.is_search_needed !== undefined) {
    const searchTag = d.is_search_needed ? '<span style="color:#4caf50">✅ 需要搜索</span>' : '<span style="color:#ff9800">⏭️ 无需搜索</span>';
    detailHtml += `<div class="debug-recall-keywords">即时哨兵判断: ${searchTag}</div>`;
  }
  if (d.recall_topic) {
    detailHtml += `<div class="debug-recall-keywords">📌 话题: <span style="color:#4fc3f7">${escHtml(d.recall_topic)}</span></div>`;
  }
  if (d.recall_keywords) {
    detailHtml += `<div class="debug-recall-keywords">🏷️ 关键词: ${escHtml(d.recall_keywords)}</div>`;
  }
  if (d.recall_query) {
    detailHtml += `<h4>🔍 向量匹配查询</h4><div class="debug-recall-query">${escHtml(d.recall_query)}</div>`;
  }
  if (!d.recall_verdict && d.debug_top6 && d.debug_top6.length > 0) {
    const topItems = d.debug_top6.map((m, i) => {
      const passed = m.score >= 0.45;
      return `<div class="debug-mem-item ${passed ? '' : 'below-threshold'}"><span class="score">${m.score.toFixed(4)}</span><span class="score-detail">vec:${m.vec_sim.toFixed(3)} kw:${m.kw_score.toFixed(3)} imp:${m.importance.toFixed(2)}</span><span class="content">${escHtml(m.content)}</span>${!passed ? '<span class="threshold-tag">未达标</span>' : ''}</div>`;
    }).join('');
    detailHtml += `<h4>📊 记忆库 Top6 得分 (阈值 0.45)</h4>${topItems}`;
  }
  if (!d.recall_verdict && d.recalled_memories && d.recalled_memories.length > 0) {
    const envObj = d?.runtime_info?.environment;
    const hasFilterOrBackfill = !!(
      envObj && ((Number(envObj.deduped_recalled_count || 0) > 0) || (Number(envObj.backfilled_recalled_count || 0) > 0))
    );
    const recalledHeading = hasFilterOrBackfill
      ? `🧠 召回候选 (${d.recalled_memories.length} 条)`
      : `🧠 实际召回记忆 (${d.recalled_memories.length} 条)`;
    const memItems = d.recalled_memories.map(m => `<div class="debug-mem-item"><span class="score">${m.score.toFixed(4)}</span><span class="type">${escHtml(m.type)}</span><span class="content">${escHtml(m.content)}</span></div>`).join('');
    detailHtml += `<h4>${recalledHeading}</h4>${memItems}`;
  }
  if (d.recall_verdict) detailHtml += RecallVerdict.html(d.recall_verdict);
  detailHtml += _buildCarriedMemoriesSectionHtml(d);
  if (d.prompt_messages && d.prompt_messages.length > 0) {
    const pmItems = d.prompt_messages.map(m => {
      const roleCls = m.role === 'user' ? 'user' : 'assistant';
      return `<div class="debug-prompt-item"><span class="debug-prompt-role ${roleCls}">[${escHtml(m.role)}]</span> <span class="debug-prompt-text">${escHtml(m.content)}</span></div>`;
    }).join('');
    detailHtml += `<h4>📝 完整 Prompt (${d.prompt_count || d.prompt_messages.length} 条)</h4><div class="debug-prompt-list">${pmItems}</div>`;
  }
  detailHtml += _buildReasoningSectionHtml(d.reasoning_content);
  detailHtml += _buildOutputSectionHtml(d);
  return detailHtml;
}

function _formatSystemLogForCopy(d) {
  const lines = [];
  lines.push(`[${d._ts || ''}] ${d.model || '?'}`);
  if (d.conv_id) lines.push(`对话 ID: ${d.conv_id}`);
  if (d.source) lines.push(`来源: ${d.source}`);
  if (d.status) lines.push(`状态: ${systemLogStatus(d.status)}`);
  if (d.duration_seconds != null) lines.push(`耗时: ${d.duration_seconds} 秒`);
  _formatRuntimeInfoForCopy(d.runtime_info, lines);
  _formatGenerationParamsForCopy(d.generation_params, lines);
  _formatToolExecutionsForCopy(d.tool_executions, lines);
  if (d.redacted || (d.redaction_info && d.redaction_info.count)) {
    const info = d.redaction_info || {};
    lines.push(`脱敏标记: 已脱敏 ${info.count || 0} 处 | 规则: ${(info.rules || []).join(', ') || 'unknown'} | 字段: ${(info.fields || []).join(', ') || 'unknown'}`);
  }
  if (d.usage) lines.push(`Token 用量: ${JSON.stringify(d.usage)}`);
  const creditsForCopy = _extractKiroCredits(d);
  if (creditsForCopy !== null) lines.push(`Kiro 积分: ${_formatKiroCredits(creditsForCopy)}`);
  if (d.has_error && d.error_text) lines.push(`错误: ${d.error_text}`);
  if (d.recall_topic) lines.push(`话题: ${d.recall_topic}`);
  if (d.recall_keywords) lines.push(`关键词: ${d.recall_keywords}`);
  if (d.recall_query) lines.push(`向量匹配查询:\n${d.recall_query}`);
  if (!d.recall_verdict && d.debug_top6 && d.debug_top6.length > 0) {
    lines.push('记忆库 Top6:');
    d.debug_top6.forEach((m, i) => {
      lines.push(`${i + 1}. score=${m.score} vec=${m.vec_sim} kw=${m.kw_score} imp=${m.importance}\n${m.content || ''}`);
    });
  }
  if (d.recall_verdict) lines.push(RecallVerdict.copy(d.recall_verdict));
  const envForCopy = d?.runtime_info?.environment;
  const dedupCntCopy = Number(envForCopy?.deduped_recalled_count || 0) || 0;
  const backfillCntCopy = Number(envForCopy?.backfilled_recalled_count || 0) || 0;
  if (!d.recall_verdict && d.recalled_memories && d.recalled_memories.length > 0) {
    lines.push((dedupCntCopy > 0 || backfillCntCopy > 0) ? '召回候选记忆:' : '实际召回记忆:');
    d.recalled_memories.forEach((m, i) => {
      lines.push(`${i + 1}. score=${m.score} type=${m.type || ''}\n${m.content || ''}`);
    });
  }
  const sentForCopy = Array.isArray(envForCopy?.sent_recalled_memories) ? envForCopy.sent_recalled_memories : [];
  if (!d.recall_verdict && (dedupCntCopy > 0 || backfillCntCopy > 0) && sentForCopy.length > 0) {
    lines.push('本次实际发送记忆(含补位):\n' + sentForCopy.map((m, i) => `${i + 1}. ${m.backfilled ? '[补位] ' : ''}${m.content || ''}`).join('\n'));
  }
  const carriedForCopy = Array.isArray(envForCopy?.carried_memories) ? envForCopy.carried_memories : [];
  if (carriedForCopy.length > 0) {
    lines.push('热会话沿用记忆:\n' + carriedForCopy.map((m, i) => `${i + 1}. [第 #${m.turn || '?'} 轮] ${m.content || ''}`).join('\n'));
  }
  if (d.prompt_messages && d.prompt_messages.length > 0) {
    lines.push('完整 Prompt:');
    d.prompt_messages.forEach((m, i) => {
      lines.push(`--- ${i + 1}. ${m.role} ---\n${m.content || ''}`);
    });
  }
  if (d.reasoning_content) {
    lines.push(`思考 / 推理过程:\n${d.reasoning_content}`);
  }
  if (d.output_text) {
    lines.push(`模型最终输出:\n${d.output_text}`);
  } else if (d.final_output) {
    lines.push(`模型最终输出:\n${d.final_output}`);
  }
  if (d.final_output && d.output_text && d.final_output !== d.output_text) {
    lines.push(`最终呈现输出:\n${d.final_output}`);
  }
  if (d.output_data !== undefined && d.output_data !== null && d.output_data !== '') {
    const dataText = _sysJson(d.output_data);
    if (dataText && dataText !== d.output_text && dataText !== d.final_output) {
      lines.push(`结构化输出数据:\n${dataText}`);
    }
  }
  return lines.join('\n\n');
}

async function copySystemLogEntry(id) {
  const item = systemLogs.find(log => log._id === id);
  if (!item) return;
  try {
    await navigator.clipboard.writeText(_formatSystemLogForCopy(item));
    if (typeof showToast === 'function') showToast('已复制本条系统日志全文');
    else (typeof aionAlert === 'function' ? aionAlert : alert)('已复制本条系统日志全文');
  } catch (e) {
    console.error('复制系统日志失败:', e);
  }
}

async function copyAllSystemLogs() {
  const targets = getFilteredSystemLogs();
  if (!targets.length) return;
  try {
    await navigator.clipboard.writeText(targets.map(_formatSystemLogForCopy).join('\n\n==============================\n\n'));
    const msg = sysLogFilter === 'all' ? '已复制全部系统日志' : '已复制当前筛选的系统日志';
    if (typeof showToast === 'function') showToast(msg);
    else (typeof aionAlert === 'function' ? aionAlert : alert)(msg);
  } catch (e) {
    console.error('复制全部系统日志失败:', e);
  }
}

function systemLogStatus(status) {
  return { running: '调用中', success: '成功', error: '失败', cancelled: '已中断' }[status] || status;
}

const _SYS_CACHE_MISS_LABELS = {
  no_active_session: '首次',
  ttl_expired: '空闲过期',
  instructions_changed: '指令变更',
  overlap_miss: '历史变化',
  reply_mismatch: '回复变动',
  turn_limit: '轮次上限',
  delta_images_blocked: '含图重建',
  state_revoked: '状态已撤回',
  session_reconnect: '断连重建',
};

const _SYS_CACHE_SLOT_LABELS = {
  schedule: '日程',
  recent_thoughts: '近期想法',
  location: '位置信息',
  health_summary: '健康数据',
  device_context: '设备状态',
  background_memory: '背景记忆',
  window_toc: '前情目录',
  post_sentinel: '近期生活与待办',
  external_memories: '外部回忆',
  recalled_memories: '重复记忆',
};

function _buildCarriedMemoriesSectionHtml(d) {
  const env = d?.runtime_info?.environment;
  if (!env || typeof env !== 'object') return '';
  const carried = Array.isArray(env.carried_memories) ? env.carried_memories : [];
  const sent = Array.isArray(env.sent_recalled_memories) ? env.sent_recalled_memories : [];
  const dedupCnt = Number(env.deduped_recalled_count || 0) || 0;
  const backfillCnt = Number(env.backfilled_recalled_count || 0) || 0;
  const hasFilterOrBackfill = dedupCnt > 0 || backfillCnt > 0;
  if (!carried.length && !hasFilterOrBackfill) return '';
  const noteParts = [];
  if (dedupCnt > 0) {
    noteParts.push(`本轮跳过 ${dedupCnt} 条重复记忆${backfillCnt > 0 ? `，补位 ${backfillCnt} 条新记忆` : ''}`);
  }
  const noteHtml = noteParts.length ? `<div class="syslog-note" style="margin-bottom:6px;">${_sysEsc(noteParts.join(' · '))}</div>` : '';
  let sentHtml = '';
  if (hasFilterOrBackfill && sent.length) {
    sentHtml = '<div class="syslog-tool-lbl" style="margin-bottom:4px;">本次实际发送（含补位）</div>'
      + sent.map(m => (
        `<div class="debug-mem-item"><span class="type">${m?.backfilled ? '补位' : '本轮'}</span><span class="content">${_sysEsc(m?.content || '')}</span></div>`
      )).join('');
  }
  let carriedHtml = '';
  if (carried.length) {
    const subLabel = sentHtml ? '<div class="syslog-tool-lbl" style="margin:6px 0 4px;">前序轮次沿用</div>' : '';
    carriedHtml = subLabel + carried.map(m => (
      `<div class="debug-mem-item"><span class="type">第 #${Number(m?.turn) || '?'} 轮</span><span class="content">${_sysEsc(m?.content || '')}</span></div>`
    )).join('');
  }
  const title = carried.length ? `♻️ 热会话沿用记忆（${carried.length} 条，来自前序轮次）` : '♻️ 热会话记忆去重记录';
  return `<details class="syslog-section"><summary class="syslog-section-summary">${title}</summary><div class="syslog-section-body">${noteHtml}${sentHtml}${carriedHtml}</div></details>`;
}

function _formatCacheChars(chars) {
  const n = Number(chars) || 0;
  return n >= 1000 ? `${(n / 1000).toFixed(1)}k 字` : `${n} 字`;
}

function _extractEntryTokenCache(d) {
  const u = d?.usage;
  if (!u || typeof u !== 'object') return { input: 0, cached: 0 };
  const raw = u.raw && typeof u.raw === 'object' ? u.raw : {};
  if ('promptTokenCount' in raw) {
    return {
      input: Number(raw.promptTokenCount || 0) || 0,
      cached: Number(raw.cachedContentTokenCount || 0) || 0,
    };
  }
  const input = Number(raw.prompt_tokens ?? raw.input_tokens ?? u.prompt_tokens ?? 0) || 0;
  const cached = Number(
    raw.prompt_tokens_details?.cached_tokens
    ?? raw.cached_input_tokens
    ?? raw.cache_read_input_tokens
    ?? raw.cache_read_tokens
    ?? 0
  ) || 0;
  return { input, cached };
}

function _buildCacheStatusHtml(d) {
  const env = d?.runtime_info?.environment;
  if (!env || typeof env !== 'object' || typeof env.session_reuse !== 'boolean') return '';
  if (env.session_reuse) {
    const turn = Number(env.thread_turn) || 1;
    const savedChars = Number(env.prompt_saved_chars ?? env.deduped_saved_chars ?? 0) || 0;
    const slots = Array.isArray(env.deduped_slots) ? env.deduped_slots : [];
    const slotNames = slots.map(s => {
      const base = String(s || '').replace(/#\d+$/, '');
      return _SYS_CACHE_SLOT_LABELS[base] || base;
    }).filter(Boolean);
    const title = slotNames.length ? `已去重慢变块: ${slotNames.join('、')}` : '已复用热会话增量续写';
    const savedText = savedChars > 0 ? ` · 省 ${_formatCacheChars(savedChars)}` : '';
    return ` <span class="syslog-mem" title="${_sysEsc(title)}">⚡ 复用 #${turn}${_sysEsc(savedText)}</span>`;
  }
  const rawReason = String(env.cache_miss_reason || '').trim();
  const reasonLabel = _SYS_CACHE_MISS_LABELS[rawReason] || rawReason || '新会话';
  const title = rawReason ? `新建原因: ${rawReason}` : '新建 CLI 会话';
  return ` <span class="syslog-mem none" title="${_sysEsc(title)}">🔄 新建会话 (${_sysEsc(reasonLabel)})</span>`;
}

function _buildCacheSummaryBannerHtml(entries) {
  const list = Array.isArray(entries) ? entries : [];
  let tracked = 0;
  let reused = 0;
  let savedChars = 0;
  let totalIn = 0;
  let totalCached = 0;
  for (const d of list) {
    const env = d?.runtime_info?.environment;
    if (!env || typeof env !== 'object' || typeof env.session_reuse !== 'boolean') continue;
    tracked += 1;
    if (env.session_reuse) reused += 1;
    savedChars += Number(env.prompt_saved_chars ?? env.deduped_saved_chars ?? 0) || 0;
    const tok = _extractEntryTokenCache(d);
    totalIn += tok.input;
    totalCached += tok.cached;
  }
  if (!tracked) return '';
  const reusePct = Math.round((reused * 100) / tracked);
  const parts = [`⚡ 上下文复用 ${reused}/${tracked} (${reusePct}%)`];
  if (totalIn > 0) parts.push(`缓存命中率 ${Math.round((totalCached * 100) / totalIn)}%`);
  if (savedChars > 0) parts.push(`累计省 ${_formatCacheChars(savedChars)}`);
  return `<div class="syslog-cache-summary" style="padding:6px 10px;border-bottom:1px solid var(--border);font-size:11px;color:var(--text2);background:var(--surface2, rgba(128,128,128,0.06));">${_sysEsc(parts.join(' · '))}</div>`;
}

function renderSystemLogList() {
  const el = $("sysLogList");
  const countEl = $("sysLogCount");
  if (!el) return;
  _cancelScheduledSystemLogRender();
  sysLogRenderDirty = false;
  const api = typeof SysLogFilter !== 'undefined' ? SysLogFilter : null;
  const activeFilter = api && typeof sysLogFilter !== 'undefined' ? api.normalizeFilter(sysLogFilter) : 'all';
  if (typeof renderSystemLogFilters === 'function') renderSystemLogFilters();
  const visibleLogs = api ? api.filterLogs(systemLogs, activeFilter) : systemLogs;
  if (countEl) {
    countEl.textContent = api
      ? api.formatCountSummary({
          prefix: '主私聊',
          total: systemLogs.length,
          filteredCount: visibleLogs.length,
          activeFilter,
          suffix: '（不含聊天室，保留最近 100 条）',
          filteredSuffix: '（保留最近 100 条）',
        })
      : `主私聊 · 共 ${systemLogs.length} 条（不含聊天室，保留最近 100 条）`;
  }
  if (visibleLogs.length === 0) {
    const emptyText = api ? api.emptyMessage(systemLogs.length, activeFilter) : '暂无日志';
    el.innerHTML = `<div class="syslog-empty">${emptyText}</div>`;
    return;
  }
  const summaryHtml = _buildCacheSummaryBannerHtml(visibleLogs);
  el.innerHTML = summaryHtml + visibleLogs.map(d => {
    const u = d.usage;
    const tokenText = _buildTokenHtml(u, d);
    const cacheText = _buildCacheStatusHtml(d);
    const isError = d.has_error && !(api && typeof api.isMutedError === 'function' && api.isMutedError(d));
    const memCount = d.recalled_memories ? d.recalled_memories.length : 0;
    const carried = Array.isArray(d?.runtime_info?.environment?.carried_memories) ? d.runtime_info.environment.carried_memories : [];
    let memText = memCount > 0 ? `🧠 召回 ${memCount} 条记忆` : '🧠 无相关记忆';
    let memCls = memCount > 0 ? 'syslog-mem' : 'syslog-mem none';
    let memTitle = '';
    if (carried.length > 0) {
      memText = memCount > 0 ? `🧠 召回 ${memCount} 条 · 沿用 ${carried.length} 条` : `🧠 沿用 ${carried.length} 条记忆`;
      memCls = 'syslog-mem';
      memTitle = ' title="沿用本热会话前序轮次召回的记忆"';
    }
    const detailId = 'sd_' + d._id;
    const detailHtml = _buildSystemLogDetailHtml(d);
    const hasDetail = detailHtml.length > 0;
    const errorTag = isError ? '<span class="syslog-error-tag">❌ 错误</span>' : '';
    const redactedTag = d.redacted ? '<span class="syslog-redacted-tag">🔒 已脱敏</span>' : '';
    const entryCls = isError ? 'syslog-entry error-entry' : 'syslog-entry';
    return `<div class="${entryCls}">
      <span class="syslog-time">${d._ts}</span>
      ${errorTag}
      ${redactedTag}
      <span class="syslog-model">📦 ${escHtml(d.model || '?')}</span>
      ${d.source ? `<span class="syslog-mem">${escHtml(d.source)}</span>` : ''}
      ${d.status ? `<span class="syslog-mem">${escHtml(systemLogStatus(d.status))}${d.duration_seconds != null ? ` · ${d.duration_seconds} 秒` : ''}</span>` : ''}
      <span class="syslog-tokens">${tokenText}</span>${cacheText}
      <span class="${memCls}"${memTitle}>${memText}</span>
      ${hasDetail ? `<button class="syslog-detail-toggle" onclick="toggleSysLogDetail('${detailId}')">详情 ▾</button>` : ''}
      ${hasDetail ? `<button class="syslog-copy-btn" onclick="copySystemLogEntry('${d._id}')">复制全文</button>` : ''}
      ${hasDetail ? `<div class="syslog-detail" id="${detailId}">${detailHtml}</div>` : ''}
    </div>`;
  }).join('');
}

function toggleSysLogDetail(id) {
  const el = document.getElementById(id);
  if (!el) return;
  el.classList.toggle('show');
  // previousElementSibling would be the copy button; only relabel the toggle.
  const btn = el.parentElement?.querySelector('.syslog-detail-toggle');
  if (btn) {
    btn.textContent = el.classList.contains('show') ? '收起 ▴' : '详情 ▾';
  }
}

function openSystemLog() {
  // 清除红色闪烁，并记录当前错误已读，避免刷新列表或切回标签页时重新闪红
  _markSystemLogErrorsRead(systemLogs);
  _syncSystemLogUnreadState();
  if (typeof SysLogArchive !== 'undefined' && typeof SysLogArchive.onOpen === 'function') {
    SysLogArchive.onOpen('private');
  }
  $("sysLogModal")?.classList?.add("show");
  _cancelScheduledSystemLogRender();
  sysLogRenderDirty = false;
  renderSystemLogList();
  return loadSystemLogs({ markRead: true });
}
function closeSystemLog() {
  $("sysLogModal")?.classList?.remove("show");
  _cancelScheduledSystemLogRender();
}
async function clearSystemLog() {
  try {
    await api('DELETE', '/api/system-logs?scope=private');
  } catch (e) {
    showToast('日志清空失败，请稍后重试');
    return;
  }
  ++sysLogLoadVersion;
  systemLogs = [];
  saveLocalSystemLogs();
  _syncSystemLogUnreadState();
  _cancelScheduledSystemLogRender();
  if (_isSystemLogModalOpen()) {
    sysLogRenderDirty = false;
    renderSystemLogList();
  } else {
    sysLogRenderDirty = true;
  }
}

function clearSystemLogErrorMarks() {
  // 只清掉报错的红色标记，日志条目本身保留，详情里仍能看到错误原文。
  const filterApi = _getSysLogFilterApi();
  if (!filterApi || typeof filterApi.muteErrors !== 'function') {
    showToast('功能暂时不可用，请刷新页面重试');
    return;
  }
  const muted = filterApi.muteErrors(systemLogs);
  _markSystemLogErrorsRead(systemLogs);
  _syncSystemLogUnreadState();
  _cancelScheduledSystemLogRender();
  if (_isSystemLogModalOpen()) {
    sysLogRenderDirty = false;
    renderSystemLogList();
  } else {
    sysLogRenderDirty = true;
  }
  showToast(muted > 0 ? `已清除 ${muted} 条报错的红色标记` : '当前没有需要清除的报错');
}

if (typeof SysLogArchive !== 'undefined' && typeof SysLogArchive.registerHost === 'function') {
  SysLogArchive.registerHost('private', {
    renderDetailHtml: d => _buildSystemLogDetailHtml(d),
    formatForCopy: d => _formatSystemLogForCopy(d),
    formatStatus: s => systemLogStatus(s),
    toast: msg => (typeof showToast === 'function' ? showToast(msg) : (typeof alert === 'function' ? alert(msg) : undefined)),
  });
}

// ── 星标消息 ──
async function toggleStar(msgId) {
  try {
    const res = await api("PATCH", `/api/messages/${msgId}/star`);
    if (res.error) return;
    // WebSocket broadcast 会自动更新 currentMessages 并 renderMessages
  } catch(e) { console.error('星标切换失败:', e); }
}

let msgFeedbackPopover = null;
let msgReasoningPopover = null;

function closeMsgReasoningPopover() {
  if (msgReasoningPopover) {
    msgReasoningPopover.remove();
    msgReasoningPopover = null;
  }
}

function openMsgReasoning(ev, msgId) {
  ev?.stopPropagation?.();
  closeMsgMenus();
  closeMsgFeedbackPopover();
  closeMsgReasoningPopover();
  const reasoning = currentMessages.find(m => m.id === msgId)?.reasoning_content || '';
  if (!reasoning.trim()) return;
  if (window.LetterTheme?.reasoning(ev?.currentTarget, reasoning)) return;
  const pop = document.createElement('div');
  pop.className = 'msg-reasoning-popover';
  const title = document.createElement('div');
  title.className = 'msg-reasoning-title';
  title.textContent = '思考过程';
  const content = document.createElement('div');
  content.className = 'msg-reasoning-content';
  content.textContent = reasoning;
  pop.append(title, content);
  document.body.appendChild(pop);
  msgReasoningPopover = pop;
  const trigger = ev?.currentTarget;
  const rect = trigger?.getBoundingClientRect?.();
  const messageRect = trigger?.closest?.('.msg-row')?.getBoundingClientRect?.() || rect;
  if (rect && messageRect) {
    const pad = 8;
    const width = pop.offsetWidth;
    const availableHeight = Math.max(0, messageRect.top - pad - 6);
    const heightCap = Math.min(window.innerHeight * 0.28, 260, availableHeight);
    pop.style.maxHeight = `${heightCap}px`;
    const height = pop.offsetHeight;
    pop.style.left = `${Math.min(Math.max(pad, rect.left), window.innerWidth - width - pad)}px`;
    pop.style.top = `${Math.max(pad, messageRect.top - height - 6)}px`;
  }
}

function closeMsgFeedbackPopover() {
  if (msgFeedbackPopover) {
    msgFeedbackPopover.remove();
    msgFeedbackPopover = null;
  }
}

function openMsgFeedback(ev, msgId, rating) {
  ev?.stopPropagation?.();
  closeMsgMenus();
  closeMsgFeedbackPopover();
  const msg = currentMessages.find(m => m.id === msgId);
  const label = rating === 'like' ? '喜欢的原因' : '不喜欢的原因';
  const existing = msg?.ai_feedback_rating === rating ? (msg.ai_feedback_reason || '') : '';
  const pop = document.createElement('div');
  pop.className = 'msg-feedback-popover';
  pop.innerHTML = `
    <div class="msg-feedback-title">${label}</div>
    <textarea id="msgFeedbackReason" rows="3" maxlength="600" placeholder="写一点具体原因，之后复盘会用到">${escHtml(existing)}</textarea>
    <div class="msg-feedback-footer">
      <button type="button" class="msg-feedback-cancel" onclick="closeMsgFeedbackPopover()">取消</button>
      <button type="button" class="msg-feedback-submit" onclick="submitMsgFeedback('${msgId}','${rating}')">确认</button>
    </div>`;
  document.body.appendChild(pop);
  msgFeedbackPopover = pop;

  const rect = ev?.currentTarget?.getBoundingClientRect?.();
  const pad = 8;
  if (rect) {
    const width = pop.offsetWidth || 260;
    const height = pop.offsetHeight || 160;
    let left = Math.min(Math.max(pad, rect.left), window.innerWidth - width - pad);
    let top = rect.bottom + 6;
    if (top + height > window.innerHeight - pad) top = Math.max(pad, rect.top - height - 6);
    pop.style.left = `${left}px`;
    pop.style.top = `${top}px`;
  }
  setTimeout(() => pop.querySelector('textarea')?.focus(), 0);
}

async function submitMsgFeedback(msgId, rating) {
  const reason = document.getElementById('msgFeedbackReason')?.value.trim() || '';
  if (!reason) {
    showToast('先写一点原因');
    return;
  }
  try {
    const res = await api("PATCH", `/api/messages/${encodeURIComponent(msgId)}/feedback`, { rating, reason });
    if (res.detail || res.error) {
      showToast(res.detail || res.error || '反馈保存失败');
      return;
    }
    closeMsgFeedbackPopover();
    showToast('反馈已记录');
  } catch (e) {
    console.error('反馈保存失败:', e);
    showToast('反馈保存失败');
  }
}

async function openStarredPanel() {
  closeSidebar();
  try {
    const items = await api("GET", "/api/starred-messages");
    renderStarredList(items);
  } catch(e) { console.error('加载星标失败:', e); }
  $("starredModal").classList.add("show");
}
function closeStarredPanel() { $("starredModal").classList.remove("show"); }

function renderStarredList(items) {
  const el = $("starredList");
  if (!items || items.length === 0) {
    el.innerHTML = '<div class="starred-empty">暂无星标消息</div>';
    return;
  }
  el.innerHTML = items.map(m => {
    const t = m.created_at ? new Date(m.created_at * 1000) : null;
    const timeStr = t ? `${t.getMonth()+1}/${t.getDate()} ${String(t.getHours()).padStart(2,'0')}:${String(t.getMinutes()).padStart(2,'0')}` : '';
    const convTitle = escHtml(m.conv_title || '未知对话');
    const roleLabel = m.role === 'user' ? (worldBook.user_name || '你') : (worldBook.ai_name || 'AI');
    const rawPreview = (m.content || '').replace(/<meta>[\s\S]*?<\/meta>/g, '').trim();
    const cleanPreview = m.role !== 'user' && window.ChatMarginalia?.strip
      ? window.ChatMarginalia.strip(rawPreview)
      : rawPreview;
    const preview = escHtml(cleanPreview.slice(0, 80));
    return `<div class="starred-item" onclick="jumpToStarredMsg('${m.conv_id}','${m.id}')">
      <div class="starred-item-header">
        <span class="starred-item-conv">${convTitle}</span>
        <span style="display:flex;align-items:center;gap:6px">
          <span class="starred-item-time">${timeStr}</span>
          <button class="starred-item-unstar" onclick="event.stopPropagation();unstarFromPanel('${m.id}')" title="取消星标">✕</button>
        </span>
      </div>
      <div class="starred-item-role">${roleLabel}</div>
      <div class="starred-item-preview">${preview}</div>
    </div>`;
  }).join('');
}

async function unstarFromPanel(msgId) {
  await toggleStar(msgId);
  // 刷新面板
  const items = await api("GET", "/api/starred-messages");
  renderStarredList(items);
}

async function jumpToStarredMsg(convId, msgId) {
  closeStarredPanel();
  await jumpToChatMessage(convId, msgId);
}

let _chatJumpSeq = 0;

async function jumpToChatMessage(convId, msgId) {
  const jumpSeq = ++_chatJumpSeq;
  _suppressScrollBottom = true;
  if (typeof privateHistoryPager !== 'undefined') privateHistoryPager.setJumping(true);
  try {
    // 如果不在当前对话，先切换
    if (currentConvId !== convId) {
      await selectConv(convId);
      if (currentConvId !== convId || jumpSeq !== _chatJumpSeq) return;
    }
    // 检查消息是否已在当前加载的列表中
    const existing = document.getElementById('m_' + msgId);
    if (existing) {
      existing.scrollIntoView({ behavior: 'smooth', block: 'center' });
      existing.classList.add('star-highlight');
      setTimeout(() => existing.classList.remove('star-highlight'), 2000);
      if (typeof privateHistoryPager !== 'undefined') privateHistoryPager.updateButton();
      return;
    }
    // 消息不在已加载范围，用 around API 加载
    const aroundLimit = 25;
    const msgs = await api("GET", `/api/conversations/${convId}/messages-around/${msgId}?limit=${aroundLimit}`);
    if (currentConvId !== convId || jumpSeq !== _chatJumpSeq) return;
    if (msgs.length === 0) return;
    setCurrentMessages(msgs);
    const bounds = typeof ChatHistoryPager !== 'undefined'
      ? ChatHistoryPager.computeAroundBounds(msgs, msgId, aroundLimit)
      : { hasOlder: true, hasNewer: true };
    hasMoreMessages = bounds.hasOlder;
    if (typeof privateHistoryPager !== 'undefined') {
      privateHistoryPager.enterHistorySlice({ hasNewer: bounds.hasNewer });
    }
    renderMessages();
    requestAnimationFrame(() => {
      if (currentConvId !== convId || jumpSeq !== _chatJumpSeq) return;
      const el = document.getElementById('m_' + msgId);
      if (el) {
        el.scrollIntoView({ behavior: 'smooth', block: 'center' });
        el.classList.add('star-highlight');
        setTimeout(() => el.classList.remove('star-highlight'), 2000);
      }
      if (typeof privateHistoryPager !== 'undefined') privateHistoryPager.updateButton();
    });
  } catch(e) { console.error('跳转失败:', e); } finally {
    if (jumpSeq === _chatJumpSeq) {
      requestAnimationFrame(() => {
        if (jumpSeq === _chatJumpSeq) {
          _suppressScrollBottom = false;
          if (typeof privateHistoryPager !== 'undefined') {
            privateHistoryPager.setJumping(false);
            privateHistoryPager.updateButton();
          }
        }
      });
    }
  }
}

window.jumpToGlobalSearchTarget = async function(target) {
  if (!target) return;
  if (target.source === 'aion_private') {
    closeSubPage(true);
    await jumpToChatMessage(target.target_id, target.id);
    return;
  }
  if (target.url) {
    openSubPage(target.url);
  }
};

let privateSidebarSearch = null;
function ensurePrivateSidebarSearch() {
  if (privateSidebarSearch || !window.AionSidebarSearch?.create) return privateSidebarSearch;
  privateSidebarSearch = window.AionSidebarSearch.create({
    id: 'privateSidebarSearchOverlay',
    getContext: () => ({
      source: 'aion_private',
      allLabel: '全部私聊',
      currentLabel: '当前对话',
      currentTargetId: currentConvId || '',
      items: (Array.isArray(conversations) ? conversations : []).map(c => ({
        id: c.id,
        title: c.title || '新对话',
        msgCount: Number(c.msg_count || 0) || 0,
      })),
    }),
    onSelectTarget: async convId => {
      if (!convId) return;
      await selectConv(convId);
      if (typeof sidebarMobile !== 'undefined' && sidebarMobile?.matches) closeSidebar();
    },
    onSelectMessage: async item => {
      if (!item?.target_id || !item?.id) return;
      if (typeof sidebarMobile !== 'undefined' && sidebarMobile?.matches) closeSidebar();
      await jumpToChatMessage(item.target_id, item.id);
    },
  });
  return privateSidebarSearch;
}

function openPrivateSidebarSearch(trigger) {
  ensurePrivateSidebarSearch()?.open({ trigger });
}

// ── 音乐卡片 ──
let chatMusicPresenceMeta = { source: 'chat_card', trackId: '', externalId: '', title: '', artist: '' };

function musicCardById(songId) {
  const wanted = String(songId);
  for (const cards of Object.values(msgMusicCards)) {
    const song = (cards || []).find(item => item && String(item.id) === wanted);
    if (song) return song;
  }
  return null;
}

function bindChatMusicPresence(audio) {
  if (!window.MusicPresence || !audio) return;
  MusicPresence.bind(audio, () => chatMusicPresenceMeta);
}

function renderMusicCards(msgId) {
  const cards = msgMusicCards[msgId];
  if (!cards || !cards.length) return;
  const row = document.getElementById('m_' + msgId);
  if (!row) return;
  // 有完整卡片时隐藏胶囊
  row.querySelectorAll('.music-capsule').forEach(e => e.style.display = 'none');
  // 移除旧的音乐卡片容器
  row.querySelectorAll('.music-cards-container').forEach(e => e.remove());
  const container = document.createElement('div');
  container.className = 'music-cards-container';
  cards.forEach(song => {
    container.innerHTML += buildMusicCardHtml(song);
  });
  const msgBody = row.querySelector('.msg-body');
  msgBody.appendChild(container);
}

function buildMusicCardHtml(song) {
  const cover = song.cover ? escHtml(song.cover) : '';
  const coverImg = cover ? `<img class="music-cover" src="${cover}" alt="">` : `<div class="music-cover" style="display:flex;align-items:center;justify-content:center;font-size:24px;color:var(--text3)">🎵</div>`;
  const name = escHtml(song.name || '未知歌曲');
  const artist = escHtml(song.artist || '未知歌手');
  const album = song.album ? `<div class="music-album">💿 ${escHtml(song.album)}</div>` : '';
  const songId = song.id;

  // 在线播放按钮（统一走服务端代理推流）
  const onlineBtn = `<button class="music-btn secondary" onclick="playMusicOnline(${songId})">▶ 在线播放</button>`;

  // 备选歌曲
  let candidatesHtml = '';
  if (song.candidates && song.candidates.length) {
    const items = song.candidates.map(c =>
      `<div class="cand-item" onclick="openInNetease(${c.id})">🎵 ${escHtml(c.name)} - ${escHtml(c.artist)}</div>`
    ).join('');
    candidatesHtml = `<details class="music-candidates"><summary>不是这首？看看其他结果</summary>${items}</details>`;
  }

  return `
    <div class="music-card">
      ${coverImg}
      <div class="music-info">
        <div class="music-name">${name}</div>
        <div class="music-artist">${artist}</div>
        ${album}
        <div class="music-btns">
          <button class="music-btn primary" onclick="openInNetease(${songId})">🎶 网易云播放</button>
          ${onlineBtn}
        </div>
        ${candidatesHtml}
      </div>
    </div>`;
}

function openInNetease(songId) {
  window.open('https://music.163.com/song?id=' + songId, '_blank');
}

function playMusicOnline(songId) {
  let wrap = document.getElementById('globalMusicWrap');
  if (!wrap) {
    wrap = document.createElement('div');
    wrap.id = 'globalMusicWrap';
    wrap.style.cssText = 'position:fixed;top:calc(max(34px, env(safe-area-inset-top, 0px)) + 48px);left:0;right:0;z-index:999;display:none;align-items:center;gap:8px;background:var(--surface,#1e1e1e);padding:0 12px;height:36px;box-shadow:0 2px 8px rgba(0,0,0,0.25);border-bottom:1px solid var(--border,#333);';

    const playBtn = document.createElement('button');
    playBtn.id = 'globalMusicPlayBtn';
    playBtn.textContent = '⏸';
    playBtn.style.cssText = 'background:none;border:none;font-size:16px;cursor:pointer;color:var(--text,#eee);padding:0 4px;line-height:1;flex-shrink:0;';

    const bar = document.createElement('input');
    bar.id = 'globalMusicBar';
    bar.type = 'range'; bar.min = 0; bar.max = 1000; bar.value = 0;
    bar.style.cssText = 'flex:1;height:4px;accent-color:#e53935;cursor:pointer;';

    const volWrap = document.createElement('span');
    volWrap.style.cssText = 'display:flex;align-items:center;gap:2px;flex-shrink:0;';
    const volIcon = document.createElement('span');
    volIcon.textContent = '🔉';
    volIcon.style.cssText = 'font-size:13px;cursor:pointer;user-select:none;';
    const volBar = document.createElement('input');
    volBar.id = 'globalMusicVol';
    volBar.type = 'range'; volBar.min = 0; volBar.max = 100;
    volBar.value = localStorage.getItem('musicVolume') ?? 50;
    volBar.style.cssText = 'width:52px;height:4px;accent-color:#ff9800;cursor:pointer;';

    const audio = document.createElement('audio');
    audio.id = 'globalMusicAudio';
    audio.volume = (localStorage.getItem('musicVolume') ?? 50) / 100;

    volBar.oninput = () => { audio.volume = volBar.value / 100; localStorage.setItem('musicVolume', volBar.value); volIcon.textContent = volBar.value == 0 ? '🔇' : volBar.value < 50 ? '🔉' : '🔊'; };
    volIcon.onclick = () => { if (audio.volume > 0) { volIcon.dataset.prev = volBar.value; volBar.value = 0; audio.volume = 0; volIcon.textContent = '🔇'; } else { volBar.value = volIcon.dataset.prev || 50; audio.volume = volBar.value / 100; volIcon.textContent = volBar.value < 50 ? '🔉' : '🔊'; } localStorage.setItem('musicVolume', volBar.value); };
    volWrap.appendChild(volIcon);
    volWrap.appendChild(volBar);

    playBtn.onclick = () => { if (audio.paused) { audio.play(); playBtn.textContent = '⏸'; } else { audio.pause(); playBtn.textContent = '▶'; } };
    audio.ontimeupdate = () => { if (audio.duration) bar.value = (audio.currentTime / audio.duration) * 1000; };
    bar.oninput = () => { if (audio.duration) audio.currentTime = (bar.value / 1000) * audio.duration; };
    audio.onended = () => { wrap.style.display = 'none'; playBtn.textContent = '▶'; };
    audio.onplay = () => { playBtn.textContent = '⏸'; };
    audio.onpause = () => { if (!audio.ended) playBtn.textContent = '▶'; };

    const closeBtn = document.createElement('button');
    closeBtn.textContent = '✕';
    closeBtn.style.cssText = 'background:none;border:none;font-size:14px;cursor:pointer;color:var(--text2,#888);padding:0 4px;line-height:1;flex-shrink:0;';
    closeBtn.onclick = () => {
      if (window.MusicPresence) MusicPresence.stop(audio);
      audio.pause(); audio.src = ''; wrap.style.display = 'none'; bar.value = 0;
    };

    wrap.appendChild(playBtn);
    wrap.appendChild(bar);
    wrap.appendChild(volWrap);
    wrap.appendChild(audio);
    wrap.appendChild(closeBtn);
    document.body.appendChild(wrap);
  }
  const audio = document.getElementById('globalMusicAudio');
  const song = musicCardById(songId) || {};
  chatMusicPresenceMeta = {
    source: 'chat_card',
    trackId: String(songId),
    externalId: String(songId),
    title: song.name || '',
    artist: song.artist || '',
  };
  bindChatMusicPresence(audio);
  audio.src = '/api/music/stream/' + songId;
  wrap.style.display = 'flex';
  document.getElementById('globalMusicBar').value = 0;
  document.getElementById('globalMusicPlayBtn').textContent = '⏸';
  audio.play().catch(() => {});
}

// ── 对话 ──
async function newConversation() {
  await privateModelReady;
  const preferred = localStorage.getItem("aion_preferred_model");
  const deprecated = typeof DEPRECATED_MODEL_PROVIDERS !== "undefined" ? DEPRECATED_MODEL_PROVIDERS : new Set(["gemini_cli"]);
  const hasPreferred = preferred && Array.isArray(models) && models.some(m => m.key === preferred && !deprecated.has(m.provider));
  const model = hasPreferred ? preferred : $("modelSelect").value;
  const today = new Date();
  const title = today.getFullYear() + '-' + String(today.getMonth()+1).padStart(2,'0') + '-' + String(today.getDate()).padStart(2,'0');
  const conv = await api("POST", "/api/conversations", { title, model });
  if (!conversations.find(c => c.id === conv.id)) conversations.unshift(conv);
  await selectConv(conv.id);
  closeSidebar();
}

async function selectConv(id) {
  document.getElementById('privateReplyPreparation')?.remove();
  const loadId = ++privateConversationLoadId;
  currentConvId = id;
  currentMessages = currentMessages.filter(m => m.conv_id === id);
  if (typeof privateHistoryPager !== 'undefined') privateHistoryPager.resetToLatest();
  window.aionPrivateNativeSync?.reset();
  window.onAionNativeMessages?.();
  applyPrivateIntimacyState({
    enabled: privateIntimacyEnabled(id),
    state: privateIntimacyEnabled(id) ? 'armed' : 'off',
  });
  syncPrivateIntimacy(id);
  window.AionRps?.refresh();
  window.AionCellarBar?.refresh();
  localStorage.setItem('aion_last_conv', id);
  msgDebugData = {};
  _heartWhisperMsgIds.clear();
  Object.keys(_heartWhisperContent).forEach(k => delete _heartWhisperContent[k]);
  _memoryRecordMsgIds.clear();
  Object.keys(_memoryRecordContent).forEach(k => delete _memoryRecordContent[k]);
  const conv = conversations.find(c => c.id === id);
  if (conv) {
    $("chatTitle").textContent = conv.title;
    $("modelSelect").value = conv.model;
    renderModelEffort();
    if ($("includeGroupToggle")) $("includeGroupToggle").checked = conv.include_group_messages !== false;
    if ($("includePeerDmToggle")) {
      $("includePeerDmToggle").checked = typeof conv.include_peer_dm === "boolean"
        ? conv.include_peer_dm
        : conv.include_group_messages !== false;
    }
  }
  // Fetch annotations alongside messages, but don't hold the message view
  // behind two extra network round trips.
  const annotations = Promise.all([
    api("GET", `/api/heart-whispers/by-conv/${id}`).catch(() => []),
    api("GET", `/api/memories/by-conv/${id}`).catch(() => []),
  ]);
  const revision = privateMessageRevision;
  const msgs = await api("GET", `/api/conversations/${id}/messages?limit=${MSG_PAGE_SIZE}`);
  if (loadId !== privateConversationLoadId || currentConvId !== id) return;
  if (revision !== privateMessageRevision) { refreshCurrentConversationFromServer({ replaceHistory: true }); return; }
  window.AionOfflineChat?.page('private:' + id, conv?.title, msgs, {limit: MSG_PAGE_SIZE});
  setCurrentMessages(msgs);
  hasMoreMessages = currentMessages.length >= MSG_PAGE_SIZE;
  if (typeof privateHistoryPager !== 'undefined') privateHistoryPager.resetToLatest({ fromLatestFetch: true });
  renderConvList();
  renderMessages();
  if (typeof window !== 'undefined') window.WindowTocUI?.setScope?.(id);
  $("sendBtn").disabled = false;
  closeSidebar();

  annotations.then(([hwList, mrList]) => {
    if (loadId !== privateConversationLoadId || currentConvId !== id) return;
    for (const hw of hwList) {
      _heartWhisperMsgIds.add(hw.msg_id);
      _heartWhisperContent[hw.msg_id] = hw.content;
    }
    for (const mr of mrList) {
      _memoryRecordMsgIds.add(mr.msg_id);
      if (_memoryRecordContent[mr.msg_id]) {
        _memoryRecordContent[mr.msg_id] += '\n' + mr.content;
      } else {
        _memoryRecordContent[mr.msg_id] = mr.content;
      }
    }
    // Only add the small hint badges; keep scroll position, editors and any
    // streaming reply intact when annotations arrive after the messages.
    for (const hw of hwList) _applyHeartHint(hw.msg_id);
    for (const mr of mrList) _applyMemoryHint(mr.msg_id);
  }).catch(e => console.warn('加载消息附加信息失败:', e));
}

function _compareMsgCursor(aTs, aId, bTs, bId) {
  const numA = typeof aTs === 'number' ? aTs : Number(aTs);
  const numB = typeof bTs === 'number' ? bTs : Number(bTs);
  if (Number.isFinite(numA) && Number.isFinite(numB)) {
    if (numA !== numB) return numA < numB ? -1 : 1;
  } else {
    const strA = String(aTs ?? '');
    const strB = String(bTs ?? '');
    if (strA !== strB) return strA < strB ? -1 : 1;
  }
  const idA = String(aId ?? '');
  const idB = String(bId ?? '');
  return idA === idB ? 0 : (idA < idB ? -1 : 1);
}

async function refreshCurrentConversationFromServer(options = {}) {
  if (!currentConvId) return false;
  window.onAionNativeMessages?.();
  window.AionRps?.refresh({live:true});
  const convId = currentConvId;
  try {
    api("GET", "/api/conversations").then(result => {
    conversations = result;
    renderConvList();
    const conv = conversations.find(c => c.id === convId);
    if (conv && currentConvId === convId) {
      $("chatTitle").textContent = conv.title;
      if ($("modelSelect")) $("modelSelect").value = conv.model;
      renderModelEffort();
    }
    }).catch(e => console.warn('[chat] refresh conversations failed:', e));
  } catch (e) {
    console.warn('[chat] refresh conversations failed:', e);
  }

  try {
    const revision = privateMessageRevision;
    const msgs = await api("GET", `/api/conversations/${convId}/messages?limit=${MSG_PAGE_SIZE}`);
    if (currentConvId !== convId) return false;
    if (revision !== privateMessageRevision) {
      setTimeout(() => { if (currentConvId === convId) refreshCurrentConversationFromServer(options); }, 500);
      return false;
    }
    window.AionOfflineChat?.page('private:' + convId, conversations.find(c => c.id === convId)?.title, msgs, {limit: MSG_PAGE_SIZE});
    if (sending) {
      msgs.forEach(msg => { upsertCurrentMessage(msg, { replaceTempUser: true }); serverMessageIds.add(msg.id); });
      renderMessages();
      return true;
    }
    const el = $("messages");
    const inHistorySlice = typeof privateHistoryPager !== 'undefined' && !!privateHistoryPager?.hasNewer;
    const awayFromBottom = !!(el && typeof el.scrollHeight === 'number'
      && (el.scrollHeight - el.scrollTop - el.clientHeight) >= 180);
    // 后台重读（回到前台、断线补读、从功能页返回）不打断正在看的历史：只合并变化、提示新消息。
    // 只有明确要求换成最新一页的调用方才传 replaceHistory。
    if (!options?.replaceHistory && (inHistorySlice || awayFromBottom)) {
      const prevScrollTop = el ? el.scrollTop : 0;
      let changed = false;
      const latestIds = new Set(msgs.map(m => m?.id).filter(Boolean));
      const existingServerMsgs = currentMessages.filter(m => m?.id && !String(m.id).startsWith('temp_'));
      const hasOverlap = existingServerMsgs.some(m => latestIds.has(m.id));
      const hasGap = !inHistorySlice && msgs.length >= MSG_PAGE_SIZE && existingServerMsgs.length > 0 && !hasOverlap;
      if (inHistorySlice || hasGap) {
        if (hasGap && typeof privateHistoryPager !== 'undefined') {
          privateHistoryPager.enterHistorySlice?.({ hasNewer: true });
        }
        for (const msg of msgs) {
          if (!msg?.id) continue;
          const idx = currentMessages.findIndex(m => m.id === msg.id);
          if (idx >= 0) {
            if (JSON.stringify(currentMessages[idx]) !== JSON.stringify(msg)) {
              currentMessages[idx] = msg;
              changed = true;
            }
            serverMessageIds.add(msg.id);
          } else if (!serverMessageIds.has(msg.id)) {
            serverMessageIds.add(msg.id);
            if (typeof privateHistoryPager !== 'undefined') privateHistoryPager.onLiveMessageWhileInHistory?.();
          }
        }
      } else {
        const beforeSnapshot = JSON.stringify(currentMessages);
        const tempMsgs = currentMessages.filter(m => !m?.id || String(m.id).startsWith('temp_'));
        let nextList;
        if (msgs.length === 0) {
          nextList = tempMsgs;
          hasMoreMessages = false;
        } else if (msgs.length < MSG_PAGE_SIZE) {
          nextList = [...msgs, ...tempMsgs];
          hasMoreMessages = false;
        } else {
          const head = msgs[0];
          const olderPrefix = currentMessages.filter(m => {
            if (!m?.id || String(m.id).startsWith('temp_')) return false;
            if (latestIds.has(m.id)) return false;
            return _compareMsgCursor(m.created_at, m.id, head.created_at, head.id) < 0;
          });
          nextList = [...olderPrefix, ...msgs, ...tempMsgs];
        }
        setCurrentMessages(nextList);
        changed = JSON.stringify(currentMessages) !== beforeSnapshot;
      }
      if (changed) {
        const prevSuppress = _suppressScrollBottom;
        _suppressScrollBottom = true;
        if (typeof _scrollBottomRaf !== 'undefined' && _scrollBottomRaf && typeof cancelAnimationFrame === 'function') {
          cancelAnimationFrame(_scrollBottomRaf);
          _scrollBottomRaf = 0;
        }
        try {
          renderMessages();
          if (el) el.scrollTop = prevScrollTop;
        } finally {
          _suppressScrollBottom = prevSuppress;
        }
      }
      if (typeof privateHistoryPager !== 'undefined') privateHistoryPager.updateButton?.();
      return true;
    }
    setCurrentMessages(msgs);
    hasMoreMessages = msgs.length >= MSG_PAGE_SIZE;
    if (typeof privateHistoryPager !== 'undefined') privateHistoryPager.resetToLatest({ fromLatestFetch: true });
    renderMessages();
    if (options && options.scroll) scrollBottom();
    return true;
  } catch (e) {
    console.warn('[chat] refresh current conversation failed:', e);
    return false;
  }
}
window.refreshCurrentConversationFromServer = refreshCurrentConversationFromServer;

const privateNativeMessages = window.NativeMessageSync?.create({
  read: () => window.NativeMessageSync.read(), target: () => currentConvId, field: 'conv_id',
  apply(event) {
    privateMessageRevision++;
    const msg = event.data;
    if (event.type === 'msg_deleted') {
      if (msg.id) window.AionOfflineChat?.remove('private:' + msg.conv_id, msg.id);
      currentMessages = currentMessages.filter(m => m.id !== msg.id);
    } else {
      window.AionOfflineChat?.live('private:' + msg.conv_id, conversations.find(c => c.id === msg.conv_id)?.title, msg);
      serverMessageIds.add(msg.id);
      const existsInView = currentMessages.some(m => m.id === msg.id);
      if (!existsInView && !sending && typeof privateHistoryPager !== 'undefined' && privateHistoryPager?.onLiveMessageWhileInHistory()) {
        return;
      }
      upsertCurrentMessage(msg, { replaceTempUser: true });
      if (streamingAiId === msg.id) { _cancelPrivateStreamingRender(msg.id); streamingAiId = null; _stopTypingAnim(); }
    }
    const el = $("messages");
    const prevScrollTop = el ? el.scrollTop : 0;
    const inHistory = typeof privateHistoryPager !== 'undefined' && privateHistoryPager?.hasNewer;
    const prevSuppress = _suppressScrollBottom;
    if (inHistory) _suppressScrollBottom = true;
    try {
      renderMessages();
      if (inHistory && el) el.scrollTop = prevScrollTop;
    } finally {
      if (inHistory) _suppressScrollBottom = prevSuppress;
    }
  },
});
window.onAionNativeMessages = () => privateNativeMessages?.drain();
window.aionPrivateNativeSync = privateNativeMessages;

async function loadOlderMessages() {
  if (!currentConvId || !hasMoreMessages || loadingMore) return;
  loadingMore = true;
  const oldest = currentMessages[0];
  if (!oldest) { loadingMore = false; return; }
  const el = $("messages");
  const prevHeight = el.scrollHeight;
  const convId = currentConvId;
  try {
    const older = await api("GET", `/api/conversations/${convId}/messages?limit=${MSG_PAGE_SIZE}&before=${oldest.created_at}&before_id=${encodeURIComponent(oldest.id)}`);
    if (convId !== currentConvId) return;
    if (older.length === 0) { hasMoreMessages = false; return; }
    window.AionOfflineChat?.page('private:' + convId, conversations.find(c => c.id === convId)?.title, older, {older: true});
    hasMoreMessages = older.length >= MSG_PAGE_SIZE;
    setCurrentMessages([...older, ...currentMessages]);
    renderMessages();
    // 保持滚动位置
    requestAnimationFrame(() => el.scrollTop = el.scrollHeight - prevHeight);
  } finally {
    loadingMore = false;
  }
}

const privateHistoryPager = typeof ChatHistoryPager !== 'undefined'
  ? ChatHistoryPager.create({
      pageSize: MSG_PAGE_SIZE,
      getScopeId: () => currentConvId || '',
      getContainer: () => $("messages"),
      getButton: () => $("backToLatestBtn"),
      hasMessages: () => currentMessages.length > 0,
      isScrollSuppressed: () => _suppressScrollBottom,
      getNewestCursor: () => {
        for (let i = currentMessages.length - 1; i >= 0; i--) {
          const m = currentMessages[i];
          if (m && m.id && !String(m.id).startsWith('temp_')) {
            return { ts: m.created_at, id: m.id };
          }
        }
        return null;
      },
      fetchNewer: (convId, cursor) => api(
        "GET",
        `/api/conversations/${convId}/messages?limit=${MSG_PAGE_SIZE}&after=${encodeURIComponent(cursor.ts)}&after_id=${encodeURIComponent(cursor.id)}`
      ),
      applyNewer: (newer) => {
        const el = $("messages");
        const prevScrollTop = el ? el.scrollTop : 0;
        const prevSuppress = _suppressScrollBottom;
        _suppressScrollBottom = true;
        if (_scrollBottomRaf && typeof cancelAnimationFrame === 'function') {
          cancelAnimationFrame(_scrollBottomRaf);
          _scrollBottomRaf = 0;
        }
        try {
          setCurrentMessages([...currentMessages, ...newer]);
          renderMessages();
          if (el) el.scrollTop = prevScrollTop;
        } finally {
          _suppressScrollBottom = prevSuppress;
        }
      },
      onNewerExhausted: () => {
        $("messages")?.querySelectorAll('.load-newer-bar')?.forEach(node => node.remove());
      },
      fetchAndApplyLatest: async (convId) => {
        const revision = privateMessageRevision;
        let msgs = await api("GET", `/api/conversations/${convId}/messages?limit=${MSG_PAGE_SIZE}`);
        if (convId !== currentConvId) return false;
        if (revision !== privateMessageRevision) {
          msgs = await api("GET", `/api/conversations/${convId}/messages?limit=${MSG_PAGE_SIZE}`);
          if (convId !== currentConvId) return false;
        }
        setCurrentMessages(msgs);
        hasMoreMessages = msgs.length >= MSG_PAGE_SIZE;
        renderMessages();
        scrollBottom();
        return true;
      },
      onLoadOlder: () => loadOlderMessages(),
      onCancelJump: () => { _chatJumpSeq++; },
    })
  : null;

function loadNewerMessages() { return privateHistoryPager?.loadNewer(); }
function updateBackToLatestBtn() { return privateHistoryPager?.updateButton(); }
function backToLatestMessages() { return privateHistoryPager?.backToLatest(); }

async function delConv(id) {
  const confirmed = typeof aionConfirm === 'function'
    ? await aionConfirm('确定删除此对话？', { title: '删除对话', confirmText: '删除', danger: true })
    : confirm("确定删除此对话？");
  if (!confirmed) return;
  await api("DELETE", `/api/conversations/${id}`);
  window.AionOfflineChat?.remove('private:' + id);
}

async function changeModel() {
  renderModelEffort();
  const model = $("modelSelect").value;
  if (model) localStorage.setItem("aion_preferred_model", model);
  if (!currentConvId) return;
  await api("PUT", `/api/conversations/${currentConvId}`, { model });
}

async function toggleIncludeGroupMessages() {
  const el = $("includeGroupToggle");
  if (!el || !currentConvId) return;
  const include_group_messages = !!el.checked;
  const conv = conversations.find(c => c.id === currentConvId);
  if (conv) conv.include_group_messages = include_group_messages;
  await api("PUT", `/api/conversations/${currentConvId}`, { include_group_messages });
}

async function toggleIncludePeerDmMessages() {
  const el = $("includePeerDmToggle");
  if (!el || !currentConvId) return;
  const include_peer_dm = !!el.checked;
  const conv = conversations.find(c => c.id === currentConvId);
  if (conv) conv.include_peer_dm = include_peer_dm;
  await api("PUT", `/api/conversations/${currentConvId}`, { include_peer_dm });
}

async function renameConv(id) {
  const conv = conversations.find(c => c.id === id);
  if (!conv) return;
  const newTitle = typeof aionPrompt === 'function'
    ? await aionPrompt('请输入新的对话名称', conv.title, { title: '重命名对话' })
    : prompt("重命名对话:", conv.title);
  if (newTitle !== null && newTitle.trim() && newTitle !== conv.title) {
    await api("PUT", `/api/conversations/${id}`, { title: newTitle.trim() });
  }
}

function renameCurrent() {
  if (currentConvId) renameConv(currentConvId);
}

// ── 发送/停止按钮切换 ──
function handleSendBtn() {
  if (sending || _chatControl.active || _chatControl.retryStop) { stopGeneration(); } else { send(); }
}

function _showStopBtn() {
  const btn = $("sendBtn");
  btn.disabled = false;
  btn.classList.add('stop-mode');
  btn.title = '停止本次回复';
  btn.setAttribute('aria-label', '停止本次回复');
  btn.innerHTML = '■';
}

function _showSendBtn() {
  if (_chatControl.active || _chatControl.retryStop) { _showStopBtn(); return; }
  const btn = $("sendBtn");
  btn.classList.remove('stop-mode');
  btn.title = '发送';
  btn.setAttribute('aria-label', '发送');
  btn.innerHTML = '➤';
  btn.disabled = false;
}

function _updateSendBtnState() {
  if (sending || _chatControl.active || _chatControl.retryStop) return;
  const btn = $("sendBtn");
  btn.disabled = !$("input").value.trim() && !pendingAttachments.length && !window.AionRps?.pendingRoundId();
}

const _chatControl = new ChatGenerationControl({
  surface: 'private',
  baseUrl: id => `/api/conversations/${encodeURIComponent(id)}`,
  onStart: () => _showStopBtn(),
  onPreparing(sender, generation) {
    const old = document.getElementById('privateReplyPreparation');
    if (sender === null) {
      if (old?.dataset.generationId === generation?.id) old.remove();
      return;
    }
    if (currentConvId !== generation.target) return;
    const node = old || document.createElement('div');
    node.id = 'privateReplyPreparation';
    node.className = 'reply-preparation';
    node.dataset.generationId = generation.id;
    node.setAttribute('role', 'status');
    node.textContent = '正在准备回复…';
    // Keep status outside the list: WebSocket acknowledgements rerender it.
    $('messages').after(node);
  },
  onStop(generation) {
    generation.messageIds.forEach(suppressTTSMsg);
    stopLiveTTSQueue();
    sending = false;
    _abortController = null;
    _stopTypingAnim();
    currentMessages.filter(m => generation.messageIds.has(m.id)).forEach(m => {
      m.attachments = (m.attachments || []).map(a => a?.type === 'kitchen_lookup' && a.status === 'pending'
        ? {...a,status:'stopped'} : a);
    });
    streamingAiId = null;
    currentMessages = currentMessages.filter(m => !((generation.messageIds.has(m.id) || m.id === 'temp_edit_thinking') && m.content === '...'));
    renderMessages();
    _showStopBtn();
    $('sendBtn').title = '确认后台停止';
  },
  onFinish: () => _showSendBtn(),
  onReconcile(generation, result) {
    const ids = result.message_ids || [];
    ids.forEach(suppressTTSMsg);
    if (ttsPlayOrder.some(id => ids.includes(id))) stopLiveTTSQueue();
    if (currentConvId !== generation.target) return;
    (result.messages || []).forEach(upsertCurrentMessage);
    renderMessages();
  },
  onError(message) {
    if (!_chatControl.active) _showStopBtn();
    $('sendBtn').title = message;
    addErrorToSystemLog(message);
  },
});

async function stopGeneration() {
  await _chatControl.stop();
}

function _getMaxTokens() {
  const v = parseInt($("maxTokensSlider").value) || 0;
  return v > 0 ? v : null;
}

// ── 发送消息 ──
async function send() {
  const input = $("input");
  const rpsRoundId = window.AionRps?.pendingRoundId() || "";
  const text = input.value.trim() || (rpsRoundId ? "来猜拳吧" : "");
  if (pendingAttachments.some(a => a.uploading)) {
    if (typeof showToast === 'function') showToast('图片或附件还在上传，请稍等');
    else (typeof aionAlert === 'function' ? aionAlert : alert)('图片或附件还在上传，请稍等');
    return;
  }
  if ((!text && !pendingAttachments.length) || !currentConvId || sending) return;
  if (typeof privateHistoryPager !== 'undefined' && privateHistoryPager?.hasNewer) {
    const ok = await privateHistoryPager.ensureLatestBeforeAction();
    if (!ok || !currentConvId || sending) return;
  }

  sending = true;
  _showStopBtn();
  input.value = "";
  autoResize(input);
  const attachments = window.ChatDocumentAttachments
    ? window.ChatDocumentAttachments.serializePending(pendingAttachments)
    : pendingAttachments.map(a => a.url);
  pendingAttachments.forEach(a => ChatImageUpload.release(a));
  pendingAttachments = [];
  renderPreview();

  // 立即显示用户消息（乐观更新）
  playSend();
  const tempUserMsg = { id: "temp_user", conv_id: currentConvId, role: "user", content: text, created_at: Date.now()/1000, attachments };
  upsertCurrentMessage(tempUserMsg);
  renderMessages();

  const generation = _chatControl.begin(currentConvId);
  _abortController = generation.controller;
  try {
    const contextLimit = parseInt($("contextSlider").value) || 30;
    const temperature = parseFloat($("tempSlider").value);
    const maxTokens = _getMaxTokens();
    const voiceMeta = _pendingVoiceCallSendMeta;
    _pendingVoiceCallSendMeta = null;
    const payload = { content: text, rps_round_id: rpsRoundId, context_limit: contextLimit, attachments, whisper_mode: whisperMode, temperature, max_tokens: maxTokens, tts_enabled: ttsEnabled, tts_voice: ttsVoiceId, client_id: _clientId };
    if (voiceMeta) {
      payload.voice_call = true;
      if (voiceMeta.prosody) payload.voice_prosody = voiceMeta.prosody;
    }
    const res = await _chatControl.fetch(generation, `/api/conversations/${currentConvId}/send`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(payload),
      signal: generation.controller.signal
    });

    if (res.ok) window.AionRps?.refresh();
    await _processSSEStream(res);

  } catch (err) {
    if (err.name === 'AbortError') {
      console.log("用户中止生成");
    } else {
      console.error("发送失败:", err);
      _stopTypingAnim();
      addErrorToSystemLog(`发送失败: ${err.message || err}`, $("modelSelect")?.value);
      if (streamingAiId) {
        const mi = currentMessages.findIndex(m => m.id === streamingAiId);
        if (mi >= 0 && currentMessages[mi].content === '...') {
          currentMessages.splice(mi, 1);
          renderMessages();
        }
      }
    }
  } finally {
    _cancelPrivateStreamingRender();
    if (_chatControl.isCurrent(generation)) {
      sending = false;
      streamingAiId = null;
      _abortController = null;
      _showSendBtn();
      _chatControl.finish(generation);
    }
  }
}

function privateStreamAlreadyFinal(event, messageId) {
  return serverMessageIds.has(messageId) &&
    ['start', 'cli_status', 'stream_reset', 'chunk', 'replace', 'stream_error'].includes(event.type);
}

async function _processSSEStream(res) {
    const generation = res.chatGeneration;
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let aiMsgId = null;
    let aiContent = "";
    let aiFinalAlreadyReceived = false;
    let buf = "";

    try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      const lines = buf.split("\n");
      buf = lines.pop();
      for (const line of lines) {
        if (!line.startsWith("data: ")) continue;
        try {
          const data = JSON.parse(line.slice(6));
          if (!_chatControl.accepts(data, generation)) continue;
          if (data.type === 'start') aiMsgId = data.id;
          if (privateStreamAlreadyFinal(data, aiMsgId)) { _cancelPrivateStreamingRender(aiMsgId); aiFinalAlreadyReceived = true; continue; }
          if (data.type === "tts_cancel") { cancelTTSMessage(data.data?.msg_id); continue; }
          if (data.type === "start") {
            aiMsgId = data.id;
            const existing = currentMessages.find(m => m.id === aiMsgId);
            aiFinalAlreadyReceived = !!(existing && existing.content && existing.content !== "...");
            if (aiFinalAlreadyReceived) {
              streamingAiId = null;
              continue;
            }
            streamingAiId = aiMsgId;
            upsertCurrentMessage({ id: aiMsgId, conv_id: currentConvId, role: "assistant", content: "...", created_at: Date.now()/1000 });
            renderMessages();
            _startTypingAnim(aiMsgId);
          } else if (data.type === "cli_status") {
            _updateTypingStatus(aiMsgId, data.text, data.kitchen_lookup);
          } else if (data.type === "stream_reset") {
            _cancelPrivateStreamingRender(aiMsgId);
            aiContent = "";
            const mi = currentMessages.findIndex(m => m.id === aiMsgId);
            if (mi >= 0) currentMessages[mi].content = "...";
            renderMessages();
            _startTypingAnim(aiMsgId);
          } else if (data.type === "chunk") {
            if (aiFinalAlreadyReceived || serverMessageIds.has(aiMsgId)) continue;
            _stopTypingAnim();
            aiContent += data.content;
            _schedulePrivateStreamingRender(aiMsgId, aiContent);
          } else if (data.type === "replace") {
            if (aiFinalAlreadyReceived || serverMessageIds.has(aiMsgId)) continue;
            _stopTypingAnim();
            aiContent = data.content;
            _flushPrivateStreamingRender(aiMsgId, aiContent);
          } else if (data.type === "stream_error") {
            _cancelPrivateStreamingRender(aiMsgId);
            handleRealtimeStreamError(aiMsgId, data.content, $("modelSelect")?.value, data.message);
          } else if (data.type === "debug" && aiMsgId) {
            msgDebugData[aiMsgId] = data;
            renderDebugBar(aiMsgId);
          } else if (data.type === "cam_check") {
            handleCamCheck(data.conv_id, data.model_key, aiMsgId);
          } else if (data.type === "cam_offline") {
            showCamOfflineNotice();
          } else if (data.type === "activity_check") {
            handleActivityCheck(data.conv_id, data.n, aiMsgId);
          } else if (data.type === "poi_search") {
            handlePoiSearch(data.categories, aiMsgId);
          } else if (data.type === "music") {
            msgMusicCards[data.msg_id] = data.cards;
            renderMusicCards(data.msg_id);
            scrollBottom();
            if (data.cards && data.cards.length) playMusicOnline(data.cards[0].id);
          } else if (data.type === "toy_command") {
            handleLegacyToyEvent(data);
            showToyCapsule(data.msg_id, data.commands);
          } else if (data.type === "moment_new") {
            // 朋友圈动态不在聊天界面展示
          } else if (data.type === "memory_record") {
            showMemoryRecordHint(data.msg_id, data.content);
          } else if (data.type === "video_call_incoming") {
            if (typeof videoCall !== 'undefined') videoCall.handleIncomingIndicator(data);
          } else if (data.type === "image_gen_start") {
            handleImageGenStart(data);
          } else if (data.type === "song_gen_start") {
            handleSongGenStart(data);
          }
        } catch {}
      }
    }
    _flushPrivateStreamingRender();
    if (aiMsgId) finishTTSForMsg(aiMsgId);
    if ((voiceInCall || (typeof videoCall !== 'undefined' && videoCall.active)) && !ttsEnabled) {
      notifyVoiceAiSpeaking(false);
    }
    } finally {
      _cancelPrivateStreamingRender(aiMsgId);
    }
}

// ── 消息操作 ──
async function delMsg(id) { await api("DELETE", `/api/messages/${id}`); }

function editAiMsg(id) {
  closeMsgMenus();
  const msg = currentMessages.find(m => m.id === id);
  if (!msg || msg.role !== 'assistant') return;
  if (sending || streamingAiId) {
    if (typeof showToast === 'function') showToast('请等当前回复结束，或先停止回复后再编辑');
    else (typeof aionAlert === 'function' ? aionAlert : alert)('请等当前回复结束，或先停止回复后再编辑');
    return;
  }
  const convId = currentConvId;
  const row = document.getElementById(`m_${id}`);
  window.AIMessageEditor.open(row, row?.querySelector('.private-message-flow'), msg.content,
    async content => {
      if (sending || streamingAiId) throw new Error('请先等当前回复结束再保存');
      const result = await api('PUT', `/api/messages/${encodeURIComponent(id)}`, { content });
      return result.message;
    },
    updated => {
      if (currentConvId !== convId) return;
      const index = currentMessages.findIndex(m => m.id === id);
      if (index < 0) return;
      if (updated) currentMessages[index] = updated;
      const displayMsg = messagesForDisplay(currentMessages).find(m => m.id === id) || currentMessages[index];
      if (row?.isConnected) row.outerHTML = renderPrivateMessageHTML(displayMsg);
    });
}

function editMsg(id) {
  closeMsgMenus();
  const msg = currentMessages.find(m => m.id === id);
  if (!msg) return;
  const row = document.getElementById(`m_${id}`);
  if (!row) return;
  row.classList.add('editing');
  // 编辑时合并多气泡为单气泡
  const bubbles = row.querySelector('.msg-bubbles');
  if (bubbles) { const single = document.createElement('div'); single.className = 'msg-bubble'; bubbles.replaceWith(single); }
  const bubble = row.querySelector('.msg-bubble');
  bubble.classList.add('editing');
  bubble.innerHTML = '<textarea class="edit-textarea" id="edit_' + id + '"></textarea>' +
    '<div class="edit-actions">' +
    '<button class="edit-cancel" onclick="cancelEdit(\'' + id + '\')">取消</button>' +
    '<button class="edit-save" onclick="saveEdit(\'' + id + '\')">确认</button>' +
    '</div>';
  const ta = document.getElementById('edit_' + id);
  ta.value = msg.content;
  ta.style.height = 'auto';
  ta.style.height = ta.scrollHeight + 'px';
  ta.oninput = function() { this.style.height = 'auto'; this.style.height = this.scrollHeight + 'px'; };
  ta.focus();
}

function cancelEdit(id) { renderMessages(); }

async function saveEdit(id) {
  const ta = document.getElementById('edit_' + id);
  if (!ta) return;
  const newText = ta.value.trim();
  if (!newText) return;
  const msg = currentMessages.find(m => m.id === id);
  if (!msg) return;

  // 编辑重新发送：更新消息内容 + 删除后续消息 + AI 重新回复
  sending = true;
  _showStopBtn();
  msg.content = newText;

  // 前端立即删除该消息之后的所有消息
  const idx = currentMessages.indexOf(msg);
  if (idx >= 0) currentMessages.splice(idx + 1);
  if (typeof privateHistoryPager !== 'undefined') privateHistoryPager?.resetToLatest();
  // 添加临时的 AI 思考中占位
  const tempAiId = 'temp_edit_thinking';
  upsertCurrentMessage({ id: tempAiId, conv_id: currentConvId, role: 'assistant', content: '...', created_at: Date.now()/1000 });
  renderMessages();
  _startTypingAnim(tempAiId);
  const generation = _chatControl.begin(currentConvId);
  _abortController = generation.controller;
  try {
    const contextLimit = parseInt($('contextSlider').value) || 30;
    const temperature = parseFloat($('tempSlider').value);
    const maxTokens = _getMaxTokens();
    const res = await _chatControl.fetch(generation, `/api/messages/${id}/edit-resend`, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ content: newText, context_limit: contextLimit, whisper_mode: whisperMode, temperature, max_tokens: maxTokens, tts_enabled: ttsEnabled, tts_voice: ttsVoiceId, client_id: _clientId }),
      signal: generation.controller.signal
    });

    if (!res.ok) {
      console.error('编辑重发接口错误:', res.status, res.statusText);
      _stopTypingAnim();
      // 回滚：从服务器重新加载消息
      const msgs = await api('GET', `/api/conversations/${currentConvId}/messages?limit=${MSG_PAGE_SIZE}`);
      setCurrentMessages(msgs);
      hasMoreMessages = msgs.length >= MSG_PAGE_SIZE;
      if (typeof privateHistoryPager !== 'undefined') privateHistoryPager?.resetToLatest({ fromLatestFetch: true });
      renderMessages();
      sending = false;
      _showSendBtn();
      return;
    }

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let aiMsgId = null;
    let aiContent = '';
    let buf = '';

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      const lines = buf.split('\n');
      buf = lines.pop();
      for (const line of lines) {
        if (!line.startsWith('data: ')) continue;
        try {
          const data = JSON.parse(line.slice(6));
          if (!_chatControl.accepts(data, generation)) continue;
          if (data.type === "tts_cancel") { cancelTTSMessage(data.data?.msg_id); continue; }
          if (data.type === 'start') {
            aiMsgId = data.id;
            currentMessages = currentMessages.filter(m => m.id !== tempAiId);
          }
          if (privateStreamAlreadyFinal(data, aiMsgId)) { _cancelPrivateStreamingRender(aiMsgId); continue; }
          if (data.type === 'start') {
            _stopTypingAnim();
            // 替换临时思考占位为真正的 AI 消息
            const tempIdx = currentMessages.findIndex(m => m.id === tempAiId);
            if (tempIdx >= 0) currentMessages.splice(tempIdx, 1);
            aiMsgId = data.id;
            streamingAiId = aiMsgId;
            upsertCurrentMessage({ id: aiMsgId, conv_id: currentConvId, role: 'assistant', content: '...', created_at: Date.now()/1000 });
            renderMessages();
            _startTypingAnim(aiMsgId);
          } else if (data.type === 'cli_status') {
            _updateTypingStatus(aiMsgId, data.text, data.kitchen_lookup);
          } else if (data.type === 'stream_reset') {
            _cancelPrivateStreamingRender(aiMsgId);
            aiContent = '';
            const mi = currentMessages.findIndex(m => m.id === aiMsgId);
            if (mi >= 0) currentMessages[mi].content = '...';
            renderMessages();
            _startTypingAnim(aiMsgId);
          } else if (data.type === 'chunk') {
            _stopTypingAnim();
            aiContent += data.content;
            _schedulePrivateStreamingRender(aiMsgId, aiContent);
          } else if (data.type === 'replace') {
            _stopTypingAnim();
            aiContent = data.content;
            _flushPrivateStreamingRender(aiMsgId, aiContent);
          } else if (data.type === 'stream_error') {
            _cancelPrivateStreamingRender(aiMsgId);
            handleRealtimeStreamError(aiMsgId, data.content, $("modelSelect")?.value, data.message);
          } else if (data.type === 'debug' && aiMsgId) {
            msgDebugData[aiMsgId] = data;
            renderDebugBar(aiMsgId);
          } else if (data.type === 'cam_check') {
            handleCamCheck(data.conv_id, data.model_key, aiMsgId);
          } else if (data.type === 'cam_offline') {
            showCamOfflineNotice();
          } else if (data.type === 'activity_check') {
            handleActivityCheck(data.conv_id, data.n, aiMsgId);
          } else if (data.type === 'poi_search') {
            handlePoiSearch(data.categories, aiMsgId);
          } else if (data.type === 'music') {
            msgMusicCards[data.msg_id] = data.cards;
            renderMusicCards(data.msg_id);
            scrollBottom();
            if (data.cards && data.cards.length) playMusicOnline(data.cards[0].id);
          } else if (data.type === 'toy_command') {
            handleLegacyToyEvent(data);
            showToyCapsule(data.msg_id, data.commands);
          } else if (data.type === 'moment_new') {
            // 朋友圈动态不在聊天界面展示
          } else if (data.type === 'memory_record') {
            showMemoryRecordHint(data.msg_id, data.content);
          } else if (data.type === 'video_call_incoming') {
            if (typeof videoCall !== 'undefined') videoCall.handleIncomingIndicator(data);
          } else if (data.type === 'image_gen_start') {
            handleImageGenStart(data);
          } else if (data.type === 'song_gen_start') {
            handleSongGenStart(data);
          }
        } catch {}
      }
    }
    _flushPrivateStreamingRender();
    if (aiMsgId) finishTTSForMsg(aiMsgId);
    if ((voiceInCall || (typeof videoCall !== 'undefined' && videoCall.active)) && !ttsEnabled) {
      notifyVoiceAiSpeaking(false);
    }
  } catch (err) {
    if (err.name === 'AbortError') {
      console.log("用户中止编辑重发");
    } else {
      console.error('编辑重发失败:', err);
      _stopTypingAnim();
      addErrorToSystemLog(`编辑重发失败: ${err.message || err}`, $('modelSelect')?.value);
      // 清理临时占位和未完成的 AI 消息
      currentMessages = currentMessages.filter(m => m.id !== tempAiId);
      if (streamingAiId) {
        const mi = currentMessages.findIndex(m => m.id === streamingAiId);
        if (mi >= 0 && currentMessages[mi].content === '...') {
          currentMessages.splice(mi, 1);
        }
      }
      renderMessages();
    }
  } finally {
    _cancelPrivateStreamingRender();
    if (_chatControl.isCurrent(generation)) {
      sending = false;
      streamingAiId = null;
      _abortController = null;
      _showSendBtn();
      _chatControl.finish(generation);
    }
  }
}

function copyMsg(id) {
  const msg = currentMessages.find(m => m.id === id);
  if (msg) navigator.clipboard.writeText(msg.content);
}

function branchPrivateMsg(id, modalOptions) {
  const msg = currentMessages.find(m => m.id === id);
  if (!msg || !currentConvId) return;
  if (!window.PersonaLabController || typeof window.PersonaLabController.openBranchModal !== 'function') {
    if (typeof showToast === 'function') showToast('分支组件未就绪');
    return;
  }
  const conv = conversations.find(c => c.id === currentConvId);
  window.PersonaLabController.openBranchModal({
    sourceWindowId: currentConvId,
    sourceWindowTitle: conv?.title || '私聊对话',
    sourceMessageId: msg.id,
    sourceRole: msg.role === 'assistant' ? 'assistant' : 'user',
    sourceContent: String(msg.content || '').replace(/<meta>[\s\S]*?<\/meta>/g, '').trim(),
    sourceCreatedAt: msg.created_at,
  }, modalOptions);
}

function timeTravelPrivateMsg(id) {
  branchPrivateMsg(id, { defaultTarget: 'time_travel' });
}

async function jumpToPrivateBranchSource(branchMeta) {
  if (!branchMeta || !branchMeta.source_window_id) return;
  if (currentConvId !== branchMeta.source_window_id && typeof selectConv === 'function') {
    await selectConv(branchMeta.source_window_id);
  }
  if (branchMeta.source_message_id) {
    const el = document.getElementById(`m_${branchMeta.source_message_id}`);
    if (el) {
      el.scrollIntoView({ behavior: 'smooth', block: 'center' });
      el.focus?.();
    }
  }
}

async function regenerateMsg(aiMsgId) {
  if (sending || !currentConvId) return;
  await api("DELETE", `/api/messages/${aiMsgId}`);
  if (typeof privateHistoryPager !== 'undefined' && privateHistoryPager?.hasNewer) {
    const ok = await privateHistoryPager.ensureLatestBeforeAction();
    if (!ok || sending || !currentConvId) return;
  }
  currentMessages = currentMessages.filter(m => m.id !== aiMsgId);
  renderMessages();

  sending = true;
  _showStopBtn();

  const generation = _chatControl.begin(currentConvId);
  _abortController = generation.controller;
  try {
    const cl = parseInt($("contextSlider").value) || 30;
    const temperature = parseFloat($("tempSlider").value);
    const maxTokens = _getMaxTokens();
    const mtParam = maxTokens ? `&max_tokens=${maxTokens}` : '';
    const res = await _chatControl.fetch(generation, `/api/conversations/${currentConvId}/regenerate?context_limit=${cl}&whisper_mode=${whisperMode}&temperature=${temperature}${mtParam}&tts_enabled=${ttsEnabled}&tts_voice=${encodeURIComponent(ttsVoiceId)}`, {
      method: "POST", headers: {"Content-Type": "application/json"},
      signal: generation.controller.signal
    });
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let newId = null, aiContent = "", buf = "";

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      const lines = buf.split("\n");
      buf = lines.pop();
      for (const line of lines) {
        if (!line.startsWith("data: ")) continue;
        try {
          const d = JSON.parse(line.slice(6));
          if (!_chatControl.accepts(d, generation)) continue;
          if (d.type === 'start') newId = d.id;
          if (privateStreamAlreadyFinal(d, newId)) { _cancelPrivateStreamingRender(newId); continue; }
          if (d.type === "tts_cancel") { cancelTTSMessage(d.data?.msg_id); continue; }
          if (d.type === "start") {
            newId = d.id;
            streamingAiId = newId;
            upsertCurrentMessage({ id: newId, conv_id: currentConvId, role: "assistant", content: "...", created_at: Date.now()/1000 });
            renderMessages();
            _startTypingAnim(newId);
          } else if (d.type === "cli_status") {
            _updateTypingStatus(newId, d.text, d.kitchen_lookup);
          } else if (d.type === "stream_reset") {
            _cancelPrivateStreamingRender(newId);
            aiContent = "";
            const mi = currentMessages.findIndex(m => m.id === newId);
            if (mi >= 0) currentMessages[mi].content = "...";
            renderMessages();
            _startTypingAnim(newId);
          } else if (d.type === "chunk") {
            _stopTypingAnim();
            aiContent += d.content;
            _schedulePrivateStreamingRender(newId, aiContent);
          } else if (d.type === "replace") {
            _stopTypingAnim();
            aiContent = d.content;
            _flushPrivateStreamingRender(newId, aiContent);
          } else if (d.type === "stream_error") {
            _cancelPrivateStreamingRender(newId);
            handleRealtimeStreamError(newId, d.content, $("modelSelect")?.value, d.message);
          } else if (d.type === "debug" && newId) {
            msgDebugData[newId] = d;
            renderDebugBar(newId);
          } else if (d.type === "cam_check") {
            handleCamCheck(d.conv_id, d.model_key, newId);
          } else if (d.type === "cam_offline") {
            showCamOfflineNotice();
          } else if (d.type === "activity_check") {
            handleActivityCheck(d.conv_id, d.n, newId);
          } else if (d.type === "poi_search") {
            handlePoiSearch(d.categories, newId);
          } else if (d.type === "music") {
            msgMusicCards[d.msg_id] = d.cards;
            renderMusicCards(d.msg_id);
            scrollBottom();
            if (d.cards && d.cards.length) playMusicOnline(d.cards[0].id);
          } else if (d.type === "toy_command") {
            handleLegacyToyEvent(d);
            showToyCapsule(d.msg_id, d.commands);
          } else if (d.type === "moment_new") {
            // 朋友圈动态不在聊天界面展示
          } else if (d.type === "memory_record") {
            showMemoryRecordHint(d.msg_id, d.content);
          } else if (d.type === "video_call_incoming") {
            if (typeof videoCall !== 'undefined') videoCall.handleIncomingIndicator(d);
          } else if (d.type === "image_gen_start") {
            handleImageGenStart(d);
          } else if (d.type === "song_gen_start") {
            handleSongGenStart(d);
          }
        } catch {}
      }
    }
    _flushPrivateStreamingRender();
    // TTS 由服务端流式推送，标记该消息 TTS 分段完成
    if (newId) finishTTSForMsg(newId);
    if ((voiceInCall || (typeof videoCall !== 'undefined' && videoCall.active)) && !ttsEnabled) {
      notifyVoiceAiSpeaking(false);
    }
  } catch (err) {
    if (err.name === 'AbortError') {
      console.log("用户中止重新生成");
    } else {
      console.error("重新生成失败:", err);
      _stopTypingAnim();
      addErrorToSystemLog(`重新生成失败: ${err.message || err}`, $("modelSelect")?.value);
    }
  } finally {
    _cancelPrivateStreamingRender();
    if (_chatControl.isCurrent(generation)) {
      sending = false;
      _abortController = null;
      _showSendBtn();
      _chatControl.finish(generation);
    }
  }
}

// ── AI 输入等待动画 ──
let _typingTimer = null;
function _startTypingAnim(msgId) {
  _stopTypingAnim();
  const container = document.getElementById(`m_${msgId}`);
  if (!container) return;
  const bubble = container.querySelector('.private-ai-message-content, .msg-bubble');
  if (!bubble) return;
  bubble.classList.add('typing-bubble');
  bubble.innerHTML = '<span class="typing-text">思考中</span><span class="typing-dots"><span></span><span></span><span></span></span>';
  const texts = ['思考中', '正在输入'];
  let idx = 0;
  _typingTimer = setInterval(() => {
    const label = bubble.querySelector('.typing-text');
    if (!label) { _stopTypingAnim(); return; }
    idx = (idx + 1) % texts.length;
    label.style.opacity = '0';
    setTimeout(() => { if (label.parentNode) { label.textContent = texts[idx]; label.style.opacity = '1'; } }, 200);
  }, 2500);
}
function _stopTypingAnim() {
  privateTypingStatus = null;
  if (_typingTimer) { clearInterval(_typingTimer); _typingTimer = null; }
}
function _updateTypingStatus(msgId, statusText, lookup) {
  const message = currentMessages.find(m => m.id === msgId);
  if (lookup && message) {
    _stopTypingAnim();
    message.attachments = [...(message.attachments || []).filter(a => a?.type !== 'kitchen_lookup'),lookup];
    if (message.content === '...') message.content = '';
    updatePrivateStreamingMessage(msgId,message.content);
    scrollBottom();
    return;
  }
  if (message?.attachments?.some(a => a?.type === 'kitchen_lookup' && a.status === 'pending')) return;
  privateTypingStatus = {id:msgId, text:statusText};
  // CLI 状态更新：替换 typing bubble 中的文本，保留弹跳动画
  const container = document.getElementById(`m_${msgId}`);
  if (!container) return;
  const bubble = container.querySelector('.private-ai-message-content, .msg-bubble');
  if (!bubble) return;
  if (!bubble.classList.contains('typing-bubble')) {
    // 如果 typing 动画已停止，重新启动
    bubble.classList.add('typing-bubble');
  }
  bubble.innerHTML = '<span class="typing-text"></span><span class="typing-dots"><span></span><span></span><span></span></span>';
  bubble.querySelector('.typing-text').textContent = statusText;
  // 停掉旧的循环切换定时器（不需要在"思考中"和"正在输入"之间轮换了）
  if (_typingTimer) { clearInterval(_typingTimer); _typingTimer = null; }
}

// ── [CAM_CHECK] 监控查看处理 ──
let camCheckSafetyTimer = null;
let _camCheckInProgress = false;
function dismissCamCheckIndicator() {
  camCheckMsgId = null;
  _camCheckInProgress = false;
  if (camCheckSafetyTimer) { clearTimeout(camCheckSafetyTimer); camCheckSafetyTimer = null; }
  const el = document.getElementById('cam_check_loading');
  if (el) el.remove();
}
function handleCamCheck(convId, modelKey, msgId) {
  // 去重：防止 SSE + WebSocket 双通道重复触发 UI
  if (_camCheckInProgress) return;
  _camCheckInProgress = true;
  // 通知语音模块：AI 触发了 CAM_CHECK，保持 AI 说话状态
  if (voiceInCall) {
    notifyVoiceCamCheckStart();
  }
  // 设置全局跟踪，确保 renderMessages 后能恢复
  camCheckMsgId = msgId;
  // 在当前 AI 消息下方显示加载指示器
  const aiName = worldBook.ai_name || 'AI';
  const msgRow = msgId ? document.getElementById('m_' + msgId) : null;
  if (msgRow) {
    const indicator = document.createElement('div');
    indicator.className = 'cam-check-indicator';
    indicator.id = 'cam_check_loading';
    indicator.innerHTML = `📷 ${escHtml(aiName)} 正在查看监控<span class="cam-dots"><span></span><span></span><span></span></span>`;
    const msgBody = msgRow.querySelector('.msg-body');
    (msgBody || msgRow).appendChild(indicator);
    scrollBottom();
  }

  // 保底30秒安全超时：防止AI无响应时提示一直卡着
  camCheckSafetyTimer = setTimeout(() => dismissCamCheckIndicator(), 30000);

  if (window.AionTtsAudio && typeof window.AionTtsAudio.playMonitorAlert === 'function') {
    window.AionTtsAudio.playMonitorAlert();
  } else {
    const audio = new Audio('/public/AionMonitoralart.mp3');
    audio.play().catch(() => {});
  }
  // 监控查看由服务端直接触发，前端只负责 UI 显示
}

// ── [查看动态:n] 活动动态查看处理 ──
let activityCheckMsgId = null;
let activityCheckSafetyTimer = null;
let _activityCheckInProgress = false;
let activityCheckN = 0;
function dismissActivityCheckIndicator() {
  activityCheckMsgId = null;
  activityCheckN = 0;
  _activityCheckInProgress = false;
  if (activityCheckSafetyTimer) { clearTimeout(activityCheckSafetyTimer); activityCheckSafetyTimer = null; }
  const el = document.getElementById('activity_check_loading');
  if (el) el.remove();
}
function handleActivityCheck(convId, n, msgId) {
  if (_activityCheckInProgress) return;
  _activityCheckInProgress = true;
  activityCheckMsgId = msgId;
  activityCheckN = n || 6;
  const aiName = worldBook.ai_name || 'AI';
  const minutes = activityCheckN * 10;
  const msgRow = msgId ? document.getElementById('m_' + msgId) : null;
  if (msgRow) {
    const indicator = document.createElement('div');
    indicator.className = 'activity-check-indicator';
    indicator.id = 'activity_check_loading';
    indicator.innerHTML = `📊 ${escHtml(aiName)} 正在查看过去${minutes}分钟的动态<span class="activity-dots"><span></span><span></span><span></span></span>`;
    const msgBody = msgRow.querySelector('.msg-body');
    (msgBody || msgRow).appendChild(indicator);
    scrollBottom();
  }
  activityCheckSafetyTimer = setTimeout(() => dismissActivityCheckIndicator(), 30000);
}

// ── [SELFIE/DRAW] 生图处理 ──
let imageGenMsgId = null;
let imageGenSafetyTimer = null;
function dismissImageGenIndicator() {
  imageGenMsgId = null;
  if (imageGenSafetyTimer) { clearTimeout(imageGenSafetyTimer); imageGenSafetyTimer = null; }
  const el = document.getElementById('image_gen_loading');
  if (el) el.remove();
}
function handleImageGenStart(data) {
  const msgId = data.msg_id;
  if (imageGenMsgId) return; // 防重复
  imageGenMsgId = msgId;
  const aiName = worldBook.ai_name || 'AI';
  const msgRow = msgId ? document.getElementById('m_' + msgId) : null;
  if (msgRow) {
    const indicator = document.createElement('div');
    indicator.className = 'image-gen-indicator';
    indicator.id = 'image_gen_loading';
    indicator.innerHTML = `🎨 ${escHtml(aiName)} 正在发送图片<span class="ig-dots"><span></span><span></span><span></span></span>`;
    const msgBody = msgRow.querySelector('.msg-body');
    (msgBody || msgRow).appendChild(indicator);
    scrollBottom();
  }
  // 保底120秒安全超时（生图较慢）
  imageGenSafetyTimer = setTimeout(() => dismissImageGenIndicator(), 120000);
}

let songGenMsgId = null;
let songGenSafetyTimer = null;
function dismissSongGenIndicator() {
  songGenMsgId = null;
  if (songGenSafetyTimer) { clearTimeout(songGenSafetyTimer); songGenSafetyTimer = null; }
  const el = document.getElementById('song_gen_loading');
  if (el) el.remove();
}
function handleSongGenStart(data) {
  const msgId = data.msg_id;
  if (songGenMsgId) return;
  songGenMsgId = msgId;
  const msgRow = msgId ? document.getElementById('m_' + msgId) : null;
  if (msgRow) {
    const indicator = document.createElement('div');
    indicator.className = 'song-gen-indicator';
    indicator.id = 'song_gen_loading';
    indicator.innerHTML = `歌曲谱写中....<span class="sg-dots"><span></span><span></span><span></span></span>`;
    const msgBody = msgRow.querySelector('.msg-body');
    (msgBody || msgRow).appendChild(indicator);
    scrollBottom();
  }
  songGenSafetyTimer = setTimeout(() => dismissSongGenIndicator(), 300000);
}

// ── 图片查看器（Lightbox） ──
let imageLongPressTimer = null;
let imageLongPressState = null;
let imageLongPressSuppressClickUntil = 0;

function imageInteractionAttrs() {
  return 'onclick="return openImageFromElement(event, this)" oncontextmenu="showImageSaveMenu(ChatImagePreview.original(this)); return false;" onpointerdown="startImageLongPress(event, ChatImagePreview.original(this))" onpointermove="moveImageLongPress(event)" onpointerup="cancelImageLongPress()" onpointerleave="cancelImageLongPress()" onpointercancel="cancelImageLongPress()" draggable="false"';
}

function openImageFromElement(event, img) {
  if (Date.now() < imageLongPressSuppressClickUntil) {
    if (event) event.preventDefault();
    return false;
  }
  openImageViewer(ChatImagePreview.original(img), img);
  return false;
}

function startImageLongPress(event, url) {
  if (!url) return;
  if (event.pointerType === 'mouse' && event.button !== 0) return;
  cancelImageLongPress();
  imageLongPressState = { x: event.clientX || 0, y: event.clientY || 0 };
  imageLongPressTimer = setTimeout(() => {
    imageLongPressTimer = null;
    imageLongPressSuppressClickUntil = Date.now() + 700;
    try { navigator.vibrate?.(12); } catch (e) {}
    showImageSaveMenu(url);
  }, 560);
}

function moveImageLongPress(event) {
  if (!imageLongPressState) return;
  const dx = Math.abs((event.clientX || 0) - imageLongPressState.x);
  const dy = Math.abs((event.clientY || 0) - imageLongPressState.y);
  if (dx > 12 || dy > 12) cancelImageLongPress();
}

function cancelImageLongPress() {
  if (imageLongPressTimer) clearTimeout(imageLongPressTimer);
  imageLongPressTimer = null;
  imageLongPressState = null;
}

function closeImageSaveMenu() {
  document.querySelector('.image-save-menu-overlay')?.remove();
}

function showImageSaveMenu(url) {
  if (!url) return;
  cancelImageLongPress();
  closeImageSaveMenu();
  const overlay = document.createElement('div');
  overlay.className = 'image-save-menu-overlay';
  const sheet = document.createElement('div');
  sheet.className = 'image-save-menu';

  const saveBtn = document.createElement('button');
  saveBtn.type = 'button';
  saveBtn.className = 'primary';
  saveBtn.textContent = '保存图片';
  saveBtn.addEventListener('click', () => {
    closeImageSaveMenu();
    saveImage(url).catch(() => showToast('保存图片失败，请重试'));
  });

  const viewBtn = document.createElement('button');
  viewBtn.type = 'button';
  viewBtn.textContent = '查看大图';
  viewBtn.addEventListener('click', () => {
    closeImageSaveMenu();
    openImageViewer(url);
  });

  const cancelBtn = document.createElement('button');
  cancelBtn.type = 'button';
  cancelBtn.textContent = '取消';
  cancelBtn.addEventListener('click', closeImageSaveMenu);

  sheet.append(saveBtn, viewBtn, window.ChatImageAlbum.createButton(url), cancelBtn);
  overlay.appendChild(sheet);
  overlay.addEventListener('click', (e) => {
    if (e.target === overlay) closeImageSaveMenu();
  });
  document.body.appendChild(overlay);
  requestAnimationFrame(() => overlay.classList.add('active'));
}

function openImageViewer(url, img) {
  const group = img?.closest('.chat-image-group');
  const images = group ? [...group.querySelectorAll('img')] : [];
  window.AionImageViewer.open(images.length ? images.map(ChatImagePreview.original) : [url], Math.max(0, images.indexOf(img)), {
    onSave: saveImage, onLongPress: showImageSaveMenu,
  });
}
function saveImage(url) {
  return window.AionImageViewer.saveOriginal(url);
}

// ── [HEART] 心语提示 ──
const _heartWhisperMsgIds = new Set();
const _heartWhisperContent = {};  // msgId -> content
function showHeartWhisperHint(msgId, content) {
  if (!msgId) return;
  _heartWhisperMsgIds.add(msgId);
  if (content) _heartWhisperContent[msgId] = content;
  _applyHeartHint(msgId);
}
function _applyHeartHint(msgId) {
  const msgRow = document.getElementById('m_' + msgId);
  if (!msgRow) return;
  const avatarCol = msgRow.querySelector('.msg-avatar-col');
  if (!avatarCol || avatarCol.querySelector('.heart-whisper-hint')) return;
  const hint = document.createElement('span');
  hint.className = 'heart-whisper-hint';
  hint.textContent = '💭';
  hint.onclick = (e) => { e.stopPropagation(); _showHeartWhisperCard(msgId); };
  avatarCol.appendChild(hint);
}
function _showHeartWhisperCard(msgId) {
  const content = _heartWhisperContent[msgId];
  if (!content) return;
  const overlay = document.createElement('div');
  overlay.className = 'hw-card-overlay';
  overlay.onclick = (e) => { if (e.target === overlay) overlay.remove(); };
  overlay.innerHTML = `<div class="hw-card-popup">
    <div class="hw-card-label">—— 心语 ——</div>
    <button class="hw-card-close" onclick="this.closest('.hw-card-overlay').remove()">✕</button>
    <div class="hw-card-text">${escHtml(content)}</div>
  </div>`;
  document.body.appendChild(overlay);
}

// ── [MEMORY] 记忆录入提示 ──
const _memoryRecordMsgIds = new Set();
const _memoryRecordContent = {};  // msgId -> content (多条用换行拼接)
function showMemoryRecordHint(msgId, content) {
  if (!msgId) return;
  _memoryRecordMsgIds.add(msgId);
  if (content) {
    if (_memoryRecordContent[msgId]) {
      _memoryRecordContent[msgId] += '\n' + content;
    } else {
      _memoryRecordContent[msgId] = content;
    }
  }
  _applyMemoryHint(msgId);
}
function _applyMemoryHint(msgId) {
  const msgRow = document.getElementById('m_' + msgId);
  if (!msgRow) return;
  const avatarCol = msgRow.querySelector('.msg-avatar-col');
  if (!avatarCol || avatarCol.querySelector('.memory-record-hint')) return;
  const hint = document.createElement('span');
  hint.className = 'memory-record-hint';
  hint.textContent = '💡';
  hint.title = '已记录到记忆库';
  hint.onclick = (e) => { e.stopPropagation(); _showMemoryRecordCard(msgId); };
  avatarCol.appendChild(hint);
}
function _showMemoryRecordCard(msgId) {
  const content = _memoryRecordContent[msgId];
  if (!content) return;
  const overlay = document.createElement('div');
  overlay.className = 'mr-card-overlay';
  overlay.onclick = (e) => { if (e.target === overlay) overlay.remove(); };
  overlay.innerHTML = `<div class="mr-card-popup">
    <div class="mr-card-label">—— 💡 已记录到记忆库 ——</div>
    <button class="mr-card-close" onclick="this.closest('.mr-card-overlay').remove()">✕</button>
    <div class="mr-card-text">${escHtml(content)}</div>
  </div>`;
  document.body.appendChild(overlay);
}

function showCamOfflineNotice() {
  const notice = { id: 'notice_cam_' + Date.now(), conv_id: currentConvId, role: 'assistant',
    content: '📷 摄像头未开启，Core无法查看监控信息。请先在设置中开启摄像头。', created_at: Date.now()/1000 };
  upsertCurrentMessage(notice);
  renderMessages();
  scrollBottom();
}

// ── [POI_SEARCH] 周边搜索处理 ──
let poiSearchSafetyTimer = null;
function dismissPoiSearchIndicator() {
  poiSearchMsgId = null;
  poiSearchCategories = null;
  if (poiSearchSafetyTimer) { clearTimeout(poiSearchSafetyTimer); poiSearchSafetyTimer = null; }
  const el = document.getElementById('poi_search_loading');
  if (el) el.remove();
}
function handlePoiSearch(categories, msgId) {
  const aiName = worldBook.ai_name || 'AI';
  const catText = categories.map(c => c.trim()).join('、');
  poiSearchMsgId = msgId;
  poiSearchCategories = categories;
  const msgRow = msgId ? document.getElementById('m_' + msgId) : null;
  if (msgRow) {
    const indicator = document.createElement('div');
    indicator.className = 'poi-search-indicator';
    indicator.id = 'poi_search_loading';
    indicator.innerHTML = `📍 ${escHtml(aiName)} 正在搜索附近${escHtml(catText)}<span class="poi-dots"><span></span><span></span><span></span></span>`;
    const msgBody = msgRow.querySelector('.msg-body');
    (msgBody || msgRow).appendChild(indicator);
    scrollBottom();
  }
  poiSearchSafetyTimer = setTimeout(() => dismissPoiSearchIndicator(), 45000);
}

// ── UI ──
// 移动端（手机软键盘 / Android App）回车换行，发送用屏幕上的 ➤ 按钮；
// 桌面端 Enter 发送、Shift+Enter 换行。
function _isMobileComposer() {
  const ua = navigator.userAgent || '';
  if (/Android|iPhone|iPad|iPod|Mobile|Silk|Kindle/i.test(ua)) return true;
  // iPadOS 13+ 的 UA 伪装成 Macintosh，用触点数兜底
  return /Macintosh/i.test(ua) && (navigator.maxTouchPoints || 0) > 1;
}

// Enter 直接发送；Shift+Enter 换行。中文输入法组词时的 Enter 只用于选词，不发送。
function handleKey(e) {
  if (e.key !== "Enter" || e.isComposing) return;
  if (e.shiftKey) return;
  if (_isMobileComposer()) return;
  e.preventDefault();
  send();
}

function luckinOrderStatusHtml(data) {
  const code = data && data.take_meal_code ? String(data.take_meal_code) : "";
  const takeOrderId = data && data.take_order_id ? String(data.take_order_id) : "";
  const status = data && data.order_status_name
    ? String(data.order_status_name)
    : (data && data.order_status !== undefined && data.order_status !== null ? `状态 ${data.order_status}` : "");
  const time = data && (data.take_meal_time || data.about_time) ? String(data.take_meal_time || data.about_time) : "";
  if (code) {
    const orderLine = takeOrderId ? `<div style="font-size:11px;color:rgba(255,255,255,.58);margin-top:3px">取餐序号：${escHtml(takeOrderId)}</div>` : "";
    const statusLine = status ? `<div style="font-size:11px;color:rgba(255,255,255,.58);margin-top:3px">${escHtml(status)}</div>` : "";
    return `<div style="font-size:13px;color:#fff;margin-top:8px">取餐码：<b style="font-size:18px;letter-spacing:.5px">${escHtml(code)}</b></div>${orderLine}${statusLine}`;
  }
  const main = status ? `当前状态：${status}` : "暂时还没有取餐码";
  const hint = time ? `预计：${time}` : "支付后稍等再查一次";
  return `<div style="font-size:12px;color:rgba(255,255,255,.72);margin-top:8px;line-height:1.35">${escHtml(main)}</div><div style="font-size:11px;color:rgba(255,255,255,.52);margin-top:3px">${escHtml(hint)}</div>`;
}

async function queryLuckinOrderStatus(btn) {
  const orderId = btn?.dataset?.orderId || "";
  const card = btn?.closest('.luckin-pay-card');
  const statusEl = card?.querySelector('.luckin-order-status');
  if (!orderId || !statusEl) return;
  const oldText = btn.textContent || "查询取餐码";
  btn.disabled = true;
  btn.textContent = "查询中...";
  statusEl.innerHTML = '<div style="font-size:12px;color:rgba(255,255,255,.72);margin-top:8px">正在查询订单状态...</div>';
  try {
    const res = await fetch(`/api/luckin/order/${encodeURIComponent(orderId)}`);
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.error) throw new Error(data.detail || data.error || "查询失败");
    statusEl.innerHTML = luckinOrderStatusHtml(data);
  } catch (err) {
    statusEl.innerHTML = `<div style="font-size:12px;color:#ffd1d1;margin-top:8px;line-height:1.35">${escHtml(err.message || "查询失败")}</div>`;
  } finally {
    btn.disabled = false;
    btn.textContent = oldText;
  }
}

function buildLuckinPaymentCard(item) {
  const title = escHtml(item.title || "瑞幸咖啡订单");
  const shop = item.shop ? `<div style="font-size:12px;color:rgba(255,255,255,.72);margin-top:2px">${escHtml(item.shop)}</div>` : "";
  const address = item.address ? `<div style="font-size:12px;color:rgba(255,255,255,.6);margin-top:2px;line-height:1.35">${escHtml(item.address)}</div>` : "";
  const amount = item.amount ? `<div style="font-size:13px;color:#fff;margin-top:6px">待支付：${escHtml(item.amount)}</div>` : "";
  const orderId = item.order_id ? `<div style="font-size:11px;color:rgba(255,255,255,.55);margin-top:2px">订单号：${escHtml(item.order_id)}</div>` : "";
  const hasSpecWarning = /未匹配|切换失败/.test(item.note || "");
  const noteLabel = hasSpecWarning ? "规格提醒" : "备注";
  const noteColor = hasSpecWarning ? "#ffe1a8" : "rgba(255,255,255,.66)";
  const note = item.note ? `<div style="font-size:11px;color:${noteColor};margin-top:6px;line-height:1.35">${noteLabel}：${escHtml(item.note)}</div>` : "";
  const qrUrl = item.qr_url || item.url || "";
  const qr = qrUrl ? `<img src="${escHtml(qrUrl)}" onclick="openImageViewer(this.src)" style="width:168px;max-width:100%;border-radius:8px;background:#fff;padding:8px;display:block;margin:10px auto 6px;cursor:pointer">` : "";
  const payUrl = item.pay_url || "";
  const payButton = payUrl ? `<a href="${escHtml(payUrl)}" target="_blank" rel="noopener" style="display:inline-flex;align-items:center;justify-content:center;padding:7px 12px;border-radius:999px;background:rgba(255,255,255,.16);color:#fff;text-decoration:none;font-size:13px">打开支付页</a>` : "";
  const queryButton = item.order_id ? `<button type="button" data-order-id="${escHtml(item.order_id)}" onclick="queryLuckinOrderStatus(this)" style="border:none;display:inline-flex;align-items:center;justify-content:center;padding:7px 12px;border-radius:999px;background:rgba(75,210,176,.24);color:#fff;font-size:13px;cursor:pointer">查询取餐码</button>` : "";
  const buttons = payButton || queryButton ? `<div style="display:flex;gap:8px;flex-wrap:wrap;justify-content:center;margin-top:8px">${payButton}${queryButton}</div>` : "";
  return `<div class="luckin-pay-card" style="margin-top:8px;padding:12px;border:1px solid rgba(75,210,176,.45);background:rgba(16,86,76,.42);border-radius:10px;max-width:260px">
    <div style="font-weight:700;color:#fff">瑞幸订单 · 扫码确认支付</div>
    <div style="font-size:13px;color:#fff;margin-top:4px">${title}</div>
    ${shop}${address}${amount}${orderId}${note}${qr}<div class="luckin-order-status"></div>${buttons}
  </div>`;
}

function escJsSingle(s) {
  return String(s || '').replace(/\\/g, '\\\\').replace(/'/g, "\\'").replace(/\r/g, '').replace(/\n/g, '\\n');
}

const WISH_FULFILLMENT_MARK_RE = /\u2063wish_fulfillment:([A-Za-z0-9_-]+)\u2063/;

function stripWishFulfillmentMarker(text) {
  return String(text || '').replace(WISH_FULFILLMENT_MARK_RE, '');
}

function wishFulfillmentFromContent(text) {
  const raw = String(text || '');
  const marker = raw.match(WISH_FULFILLMENT_MARK_RE);
  if (!marker) return null;
  const clean = stripWishFulfillmentMarker(raw).trim();
  const parsed = clean.match(/我捞起了【(.+?)】的愿望，愿望内容：([\s\S]*?)。现在将为他实现。?$/);
  return {
    type: 'wish_fulfillment',
    wish_id: marker[1],
    author_name: parsed ? parsed[1].trim() : '许愿者',
    content: parsed ? parsed[2].trim() : clean,
    status: 'active',
    message: clean,
  };
}

function withWishFallbackAttachments(message) {
  const atts = Array.isArray(message?.attachments) ? message.attachments : [];
  if (atts.some(item => item && typeof item === 'object' && item.type === 'wish_fulfillment')) return atts;
  const fallback = wishFulfillmentFromContent(message?.content || '');
  return fallback ? [...atts, fallback] : atts;
}

function wishCardStatusLabel(status) {
  return status === 'fulfilled' ? '已完成' : '池中';
}

function applyWishCardStatus(card, status) {
  const next = status === 'fulfilled' ? 'fulfilled' : 'active';
  card.dataset.status = next;
  const stateEl = card.querySelector('.wish-card-state');
  if (stateEl) stateEl.textContent = wishCardStatusLabel(next);
  const hint = card.querySelector('.wish-card-hint');
  if (hint) hint.textContent = next === 'fulfilled' ? '愿望已标记完成' : '愿望已放回池中';
  card.querySelectorAll('[data-wish-action]').forEach(btn => {
    const action = btn.dataset.wishAction;
    btn.disabled = (action === next);
  });
}

async function setWishCardStatus(btn, wishId, status) {
  const card = btn?.closest('.wish-fulfill-card');
  if (!wishId || !card) return;
  if (status === 'active') {
    const hint = card.querySelector('.wish-card-hint');
    if (hint) hint.textContent = card.dataset.status === 'fulfilled' ? '愿望已经完成，记录保持不变' : '愿望还在池中';
    return;
  }
  const buttons = card.querySelectorAll('[data-wish-action]');
  buttons.forEach(item => { item.disabled = true; });
  const hint = card.querySelector('.wish-card-hint');
  if (hint) hint.textContent = '更新中...';
  try {
    const res = await fetch(`/api/wishes/${encodeURIComponent(wishId)}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ status }),
    });
    if (!res.ok) throw new Error('request failed');
    const updated = await res.json();
    document.querySelectorAll('.wish-fulfill-card').forEach(item => {
      if (item.dataset.wishId === wishId) applyWishCardStatus(item, updated.status || status);
    });
  } catch (e) {
    if (hint) hint.textContent = '更新失败，稍后再试';
    buttons.forEach(item => { item.disabled = false; });
  }
}

function buildWishFulfillmentCard(item) {
  const wishId = String(item.wish_id || '');
  const status = item.status === 'fulfilled' ? 'fulfilled' : 'active';
  const idArg = escJsSingle(wishId);
  const activeDisabled = '';
  const fulfilledDisabled = status === 'fulfilled' ? ' disabled' : '';
  const authorName = escHtml(item.author_name || '许愿者');
  const content = escHtml(item.content || stripWishFulfillmentMarker(item.message || ''));
  return `<div class="wish-fulfill-card" data-wish-id="${escHtml(wishId)}" data-status="${status}">
    <div class="wish-card-head">
      <span>许愿池愿望</span>
      <span class="wish-card-state">${wishCardStatusLabel(status)}</span>
    </div>
    <div class="wish-card-from">来自【${authorName}】</div>
    <div class="wish-card-content">${content}</div>
    <div class="wish-card-actions">
      <button type="button" data-wish-action="active" onclick="setWishCardStatus(this,'${idArg}','active')"${activeDisabled}>放回池中</button>
      <button type="button" data-wish-action="fulfilled" onclick="setWishCardStatus(this,'${idArg}','fulfilled')"${fulfilledDisabled}>已完成</button>
    </div>
    <div class="wish-card-hint"></div>
  </div>`;
}

const generatedSongPlayerStore = {};
let generatedSongPlayerSeq = 0;
let generatedSongAudio = null;
let generatedSongProgressFrame = null;

function registerGeneratedSongItem(item) {
  const key = `song_${Date.now()}_${generatedSongPlayerSeq++}`;
  generatedSongPlayerStore[key] = item || {};
  return key;
}

function extractGeneratedSongLyrics(item) {
  const direct = (item && item.lyrics) ? String(item.lyrics).trim() : '';
  if (direct) return direct;
  const prompt = (item && item.prompt) ? String(item.prompt) : '';
  const match = prompt.match(/^\s*Lyrics\s*:\s*([\s\S]+)$/im);
  if (match && match[1].trim()) return match[1].trim();
  const desc = (item && item.description) ? String(item.description).trim() : '';
  return desc || '';
}

function formatGeneratedSongTime(seconds) {
  const sec = Number.isFinite(seconds) && seconds > 0 ? seconds : 0;
  const m = Math.floor(sec / 60);
  const s = Math.floor(sec % 60);
  return `${m}:${String(s).padStart(2, '0')}`;
}

function closeGeneratedSongPlayer() {
  if (generatedSongAudio && window.MusicPresence) MusicPresence.stop(generatedSongAudio);
  if (generatedSongProgressFrame) {
    cancelAnimationFrame(generatedSongProgressFrame);
    generatedSongProgressFrame = null;
  }
  if (generatedSongAudio) {
    generatedSongAudio.pause();
    generatedSongAudio.src = '';
    generatedSongAudio = null;
  }
  const overlay = document.getElementById('generatedSongPlayerOverlay');
  if (overlay) overlay.remove();
}

function openGeneratedSongPlayer(key) {
  const item = generatedSongPlayerStore[key];
  if (!item || !item.url) return;
  closeGeneratedSongPlayer();

  const title = item.title || 'AI 生成歌曲';
  const model = item.model || 'lyria-3-pro-preview';
  const lyrics = extractGeneratedSongLyrics(item);
  const overlay = document.createElement('div');
  overlay.id = 'generatedSongPlayerOverlay';
  overlay.className = 'song-player-overlay';
  overlay.innerHTML = `
    <div class="song-player-sheet" role="dialog" aria-modal="true" aria-label="歌曲播放器">
      <button class="song-player-close" type="button" aria-label="关闭">×</button>
      <div class="song-player-head">
        <div class="song-player-cover" aria-hidden="true"><span></span></div>
        <div class="song-player-info">
          <div class="song-player-kicker">Generated Song</div>
          <div class="song-player-title">${escHtml(title)}</div>
          <div class="song-player-meta">${escHtml(model)}</div>
        </div>
      </div>
      <div class="song-player-controls">
        <button class="song-player-play" type="button">播放</button>
        <div class="song-player-progress-wrap">
          <input class="song-player-progress" type="range" min="0" max="1000" value="0" aria-label="播放进度">
          <div class="song-player-time"><span class="song-player-current">0:00</span><span class="song-player-duration">0:00</span></div>
        </div>
      </div>
      <div class="song-player-lyrics-title">歌词</div>
      <div class="song-player-lyrics">${lyrics ? escHtml(lyrics) : '<span class="song-player-empty">暂无歌词</span>'}</div>
    </div>
  `;
  overlay.addEventListener('click', (e) => {
    if (e.target === overlay) closeGeneratedSongPlayer();
  });
  document.body.appendChild(overlay);
  requestAnimationFrame(() => overlay.classList.add('active'));

  const audio = new Audio(item.url);
  generatedSongAudio = audio;
  if (window.MusicPresence) {
    MusicPresence.bind(audio, () => ({ source: 'generated', title, artist: '', trackId: '' }));
  }
  const playBtn = overlay.querySelector('.song-player-play');
  const progress = overlay.querySelector('.song-player-progress');
  const currentEl = overlay.querySelector('.song-player-current');
  const durationEl = overlay.querySelector('.song-player-duration');
  const cover = overlay.querySelector('.song-player-cover');

  function setProgressValue(pct) {
    const safePct = Math.min(1000, Math.max(0, pct || 0));
    progress.value = String(safePct);
    progress.style.setProperty('--song-progress', `${safePct / 10}%`);
  }

  function updateProgress() {
    const duration = Number.isFinite(audio.duration) ? audio.duration : 0;
    const current = Number.isFinite(audio.currentTime) ? audio.currentTime : 0;
    const pct = duration > 0 ? Math.round((current / duration) * 1000) : 0;
    setProgressValue(pct);
    durationEl.textContent = formatGeneratedSongTime(duration);
    currentEl.textContent = formatGeneratedSongTime(current);
  }

  function stopProgressLoop() {
    if (generatedSongProgressFrame) {
      cancelAnimationFrame(generatedSongProgressFrame);
      generatedSongProgressFrame = null;
    }
  }

  function startProgressLoop() {
    stopProgressLoop();
    const tick = () => {
      updateProgress();
      if (generatedSongAudio === audio && !audio.paused && !audio.ended) {
        generatedSongProgressFrame = requestAnimationFrame(tick);
      }
    };
    generatedSongProgressFrame = requestAnimationFrame(tick);
  }

  overlay.querySelector('.song-player-close')?.addEventListener('click', closeGeneratedSongPlayer);
  playBtn.addEventListener('click', async () => {
    if (audio.paused) {
      try { await audio.play(); } catch(e) {}
    } else {
      audio.pause();
    }
  });
  progress.addEventListener('input', () => {
    const duration = Number.isFinite(audio.duration) ? audio.duration : 0;
    if (!duration) return;
    audio.currentTime = (Number(progress.value) / 1000) * duration;
    updateProgress();
  });
  audio.addEventListener('play', () => {
    playBtn.textContent = '暂停';
    cover.classList.add('playing');
    startProgressLoop();
  });
  audio.addEventListener('pause', () => {
    playBtn.textContent = '播放';
    cover.classList.remove('playing');
    stopProgressLoop();
    updateProgress();
  });
  audio.addEventListener('ended', () => {
    playBtn.textContent = '播放';
    cover.classList.remove('playing');
    stopProgressLoop();
    updateProgress();
  });
  audio.addEventListener('loadedmetadata', updateProgress);
  audio.addEventListener('durationchange', updateProgress);
  audio.addEventListener('timeupdate', updateProgress);
  audio.addEventListener('seeking', updateProgress);
  audio.addEventListener('seeked', updateProgress);
  updateProgress();
}

function buildGeneratedSongCard(item) {
  const key = registerGeneratedSongItem(item);
  const keyArg = escJsSingle(key);
  const url = escHtml(item.url || '');
  const title = escHtml(item.title || 'AI 生成歌曲');
  const model = escHtml(item.model || 'lyria-3-pro-preview');
  const mime = escHtml(item.mime_type || 'audio/mpeg');
  return `<div class="generated-song-card" data-song-key="${escHtml(key)}">
    <div class="generated-song-main">
      <div class="generated-song-icon" aria-hidden="true"><span></span></div>
      <div class="generated-song-copy">
        <div class="generated-song-title">${title}</div>
        <div class="generated-song-meta">${model}</div>
      </div>
    </div>
    <div class="generated-song-actions">
      <button type="button" class="generated-song-open" onclick="openGeneratedSongPlayer('${keyArg}')">打开播放器</button>
      <audio controls preload="metadata" src="${url}" type="${mime}"></audio>
    </div>
  </div>`;
}

function buildDateSummaryCard(item) {
  const title = escHtml(item.title || '约会');
  const summary = escHtml(item.summary || '');
  return `<div class="date-summary-card">
    <div class="date-summary-kicker">刚刚完成了约会</div>
    <div class="date-summary-title">${title}</div>
    ${summary ? `<div class="date-summary-text">${summary}</div>` : ''}
  </div>`;
}

function safeHttpUrl(value) {
  try {
    const url = new URL(value || '', window.location.href);
    return (url.protocol === 'http:' || url.protocol === 'https:') ? url.href : '';
  } catch (e) {
    return '';
  }
}

function getExternalLinkBridge() {
  try { if (window.AionExternal) return window.AionExternal; } catch (e) {}
  try { if (window.parent && window.parent.AionExternal) return window.parent.AionExternal; } catch (e) {}
  try { if (window.top && window.top.AionExternal) return window.top.AionExternal; } catch (e) {}
  return null;
}

function openExternalLink(event, href) {
  const url = safeHttpUrl(href);
  if (!url) return true;
  const bridge = getExternalLinkBridge();
  if (!bridge || typeof bridge.open !== 'function') return true;
  if (event && typeof event.preventDefault === 'function') event.preventDefault();
  bridge.open(url);
  return false;
}

function buildLinkPreviewCard(item) {
  if (item?.xhs && window.XhsShareCard) return window.XhsShareCard.render(item);
  const href = safeHttpUrl(item?.url || '');
  if (!href) return '';
  let host = '';
  try { host = new URL(href).hostname.replace(/^www\./, ''); } catch (e) {}
  const title = escHtml(item.title || item.site_name || host || href);
  const description = escHtml(item.description || '');
  const source = escHtml(item.site_name || host || '网页链接');
  const image = safeHttpUrl(item.image || '');
  const favicon = safeHttpUrl(item.favicon || '');
  const thumb = image
    ? `<img class="link-preview-thumb-img" src="${escHtml(image)}" alt="" loading="lazy">`
    : `<div class="link-preview-thumb-placeholder">URL</div>`;
  const icon = favicon ? `<img class="link-preview-favicon" src="${escHtml(favicon)}" alt="" loading="lazy">` : '';
  const hrefArg = escJsSingle(href);
  return `<a class="link-preview-card" href="${escHtml(href)}" target="_blank" rel="noopener noreferrer" onclick="return openExternalLink(event,'${hrefArg}')">
    <span class="link-preview-thumb">${thumb}</span>
    <span class="link-preview-body">
      <span class="link-preview-title">${title}</span>
      ${description ? `<span class="link-preview-desc">${description}</span>` : ''}
      <span class="link-preview-source">${icon}${source}</span>
    </span>
  </a>`;
}

function renderAttachments(atts) {
  if (!atts || !atts.length) return '';
  let mediaHtml = '';
  const images = [];
  let capsuleHtml = '';
  let voiceHtml = '';
  let wishHtml = '';
  const aiName = worldBook.ai_name || 'AI';
  const actorName = escHtml(String(aiName));
  atts.forEach(item => {
    if (typeof item === 'object' && item.type === 'expressive_voice') {
      mediaHtml += window.ExpressiveVoice?.render(item) || '';
    } else if (typeof item === 'object' && item.type === 'luckin_payment') {
      mediaHtml += buildLuckinPaymentCard(item);
    } else if (typeof item === 'object' && item.type === 'lounge_visit_report' && window.LoungeVisitUI) {
      const inbound = item.direction === 'inbound';
      const status = String(item.status || 'completed');
      const title = escHtml(window.LoungeVisitUI.reportTitle(
        String(aiName), String(item.partner_name || '朋友'),
        inbound ? 'inbound' : 'outbound', status,
      ));
      const summary = escHtml(String(item.summary || '这次会面已经结束。'));
      const meta = escHtml(window.LoungeVisitUI.reportMeta(
        status, item.turn_count, item.reason,
      ));
      mediaHtml += `<section class="lounge-report-card ${inbound ? 'inbound' : 'outbound'}"><div class="lounge-report-kicker">${title}</div><p>${summary}</p><small>${meta}</small></section>`;
    } else if (typeof item === 'object' && item.type === 'lounge_visit_report') {
      const inbound = item.direction === 'inbound';
      const partner = escHtml(String(item.partner_name || '朋友'));
      const title = inbound
        ? `${actorName}刚刚接待了访客${partner}。`
        : `${actorName}刚刚去${partner}那里串门回来了。`;
      const summary = escHtml(String(item.summary || '这次会面已经结束。'));
      const turns = Math.max(0, Number(item.turn_count) || 0);
      mediaHtml += `<section class="lounge-report-card ${inbound ? 'inbound' : 'outbound'}"><div class="lounge-report-kicker">${title}</div><p>${summary}</p><small>共聊了 ${turns} 回合</small></section>`;
    } else if (typeof item === 'object' && item.type === 'date_summary') {
      mediaHtml += buildDateSummaryCard(item);
    } else if (typeof item === 'object' && item.type === 'link_preview') {
      mediaHtml += buildLinkPreviewCard(item);
    } else if (typeof item === 'object' && item.type === 'web_card') {
      if (window.ChatWebCards) mediaHtml += window.ChatWebCards.render([item]);
    } else if (typeof item === 'object' && item.type === 'wish_fulfillment') {
      wishHtml += buildWishFulfillmentCard(item);
    } else if (typeof item === 'object' && item.type === 'music') {
      capsuleHtml += `<div class="music-capsule" onclick="openInNetease(${item.id})">🎵 ${escHtml(aiName)}给你点播歌曲《${escHtml(item.name)}》</div>`;
    } else if (typeof item === 'object' && item.type === 'generated_song') {
      mediaHtml += buildGeneratedSongCard(item);
    } else if (typeof item === 'object' && item.type === 'voice') {
      const dur = item.duration || 0;
      const durText = dur >= 60 ? `${Math.floor(dur/60)}:${String(Math.floor(dur%60)).padStart(2,'0')}` : `${Math.floor(dur)}"`;
      const barCount = Math.max(3, Math.min(12, Math.floor(dur * 1.5)));
      const bars = Array.from({length: barCount}, () => {
        const h = 3 + Math.floor(Math.random() * 11);
        return `<span style="height:${h}px"></span>`;
      }).join('');
      const url = escHtml(item.url || '');
      const transcript = item.transcript || '';
      voiceHtml += `<div class="voice-wrapper">`;
      voiceHtml += `<div class="voice-bubble" onclick="playVoiceMsg(this,'${url}')" data-url="${url}" ${window.VoiceFavoriteAction?.attributes(item.url, 'private') || ''}>`;
      voiceHtml += `<span class="vb-play">▶</span><span class="vb-waves">${bars}</span><span class="vb-dur">${durText}</span></div>`;
      if (transcript) {
        voiceHtml += `<div class="voice-transcript">${escHtml(transcript)}</div>`;
      }
      voiceHtml += `</div>`;
    } else if (typeof item === 'object' && item.type === 'video_clip') {
      const dur = item.duration || 0;
      const durText = dur >= 60 ? `${Math.floor(dur/60)}:${String(Math.floor(dur%60)).padStart(2,'0')}` : `${Math.floor(dur)}"`;
      const url = escHtml(item.url || '');
      const transcript = item.transcript || '';
      voiceHtml += `<div class="voice-wrapper">`;
      voiceHtml += `<div class="voice-bubble video-clip-bubble" onclick="playVideoClip(this,'${url}')" data-url="${url}">`;
      voiceHtml += `<span class="vb-play">▶</span><span style="font-size:13px">📹 视频片段</span><span class="vb-dur">${durText}</span></div>`;
      if (transcript) {
        voiceHtml += `<div class="voice-transcript">${escHtml(transcript)}</div>`;
      }
      voiceHtml += `</div>`;
    } else if (window.ChatDocumentAttachments?.isDocumentItem(item)) {
      mediaHtml += window.ChatDocumentAttachments.renderMessageCard(item);
    } else {
      const url = typeof item === 'string' ? item : (item && item.url ? item.url : '');
      if (/\.(mp4|webm|mov)$/i.test(url)) {
        mediaHtml += window.renderDelegationVideoPreview?.(url, escHtml) ||
          `<video src="${escHtml(url)}" controls preload="metadata"></video>`;
      }
      else if (/\.(mp3|wav|m4a|aac|ogg)$/i.test(url)) mediaHtml += `<audio src="${escHtml(url)}" controls preload="metadata"></audio>`;
      else if (url) {
        if (!images.length) mediaHtml += '<!--chat-images-->';
        images.push(`<img ${ChatImagePreview.attributes(url)} ${imageInteractionAttrs()}>`);
      }
    }
  });
  let html = '';
  if (voiceHtml) html += voiceHtml;
  if (wishHtml) html += wishHtml;
  if (images.length) mediaHtml = mediaHtml.replace('<!--chat-images-->', ChatImagePreview.group(images));
  if (mediaHtml) html += '<div class="msg-media">' + mediaHtml + '</div>';
  if (capsuleHtml) html += capsuleHtml;
  html += window.KitchenCards?.render(atts) || '';
  return html;
}

async function handleFileSelect(input) {
  const files = Array.from(input.files);
  input.value = '';
  for (const file of files) {
    try { await ChatImageUpload.add('/api/upload', file, pendingAttachments, renderPreview); }
    catch (err) { (typeof aionAlert === 'function' ? aionAlert : alert)(err.message); }
  }
}

// 粘贴图片与拖入附件到聊天窗口
document.addEventListener('DOMContentLoaded', () => {
  const input = $('input');
  if (input) input.addEventListener('paste', async (e) => {
    const items = e.clipboardData && e.clipboardData.items;
    if (!items) return;
    const files = Array.from(items).filter(item => item.type.startsWith('image/')).map(item => item.getAsFile()).filter(Boolean);
    if (files.length) e.preventDefault();
    for (const file of files) {
      try { await ChatImageUpload.add('/api/upload', file, pendingAttachments, renderPreview); }
      catch (err) { (typeof aionAlert === 'function' ? aionAlert : alert)(err.message); }
    }
  });
  const dropTarget = document.querySelector('main.chat-area') || document.body;
  window.ChatDocumentAttachments?.bindDropZone(dropTarget, async (files) => {
    for (const file of files) {
      try { await ChatImageUpload.add('/api/upload', file, pendingAttachments, renderPreview); }
      catch (err) { (typeof aionAlert === 'function' ? aionAlert : alert)(err.message); }
    }
  });
});

function renderPreview() {
  const area = $('previewArea');
  if (!pendingAttachments.length) { area.className = 'preview-area'; area.innerHTML = ''; _updateSendBtnState(); return; }
  area.className = 'preview-area has-files';
  area.innerHTML = pendingAttachments.map((a, i) => {
    if (window.ChatDocumentAttachments?.isDocumentItem(a)) {
      return window.ChatDocumentAttachments.renderPendingCard(a, i, 'removeAttachment');
    }
    const isVid = a.type && a.type.startsWith('video/');
    const src = escHtml(a.previewUrl || a.url || '');
    const media = isVid ? `<video src="${src}" muted></video>` : `<img src="${src}">`;
    const status = a.uploading ? `<span style="position:absolute;bottom:0;left:0;right:0;background:#000a;color:white;font-size:11px;text-align:center" role="status">${escHtml(a.status)}</span>` : '';
    return `<div class="preview-item">${media}${status}<button class="preview-remove" onclick="removeAttachment(${i})">✕</button></div>`;
  }).join('');
  _updateSendBtnState();
}

function removeAttachment(i) {
  ChatImageUpload.release(pendingAttachments[i]);
  pendingAttachments.splice(i, 1);
  renderPreview();
}

// ── 附加功能菜单 ──
function positionPlusMenu() {
  const m = $('plusMenu');
  const btn = document.querySelector('.plus-menu-wrap .upload-btn');
  if (!m || !btn) return;
  if (m.parentElement !== document.body) document.body.appendChild(m);
  m.classList.add('show');
  const btnRect = btn.getBoundingClientRect();
  const menuRect = m.getBoundingClientRect();
  const gap = 10;
  const pad = 12;
  const left = Math.min(Math.max(pad, btnRect.left), window.innerWidth - menuRect.width - pad);
  const top = Math.max(pad, btnRect.top - menuRect.height - gap);
  m.style.left = `${left}px`;
  m.style.top = `${top}px`;
}
function togglePlusMenu() {
  const m = $('plusMenu');
  if (m.classList.contains('show')) closePlusMenu();
  else positionPlusMenu();
}
function closePlusMenu() {
  $('plusMenu').classList.remove('show');
}
function insertFutureLetterPrompt() {
  const input = $('input');
  const promptText = window.SystemNoticeUI?.FUTURE_LETTER_CHAT_PROMPT || '';
  if (!input || !promptText) return;
  const existing = String(input.value || '').trim();
  input.value = existing ? `${existing}\n${promptText}` : promptText;
  if (typeof autoResize === 'function') autoResize(input);
  if (typeof _updateSendBtnState === 'function') _updateSendBtnState();
  input.focus();
}
document.addEventListener('click', e => {
  const wrap = document.querySelector('.plus-menu-wrap');
  const menu = $('plusMenu');
  if (menu && (wrap?.contains(e.target) || menu.contains(e.target))) return;
  closePlusMenu();
});
window.addEventListener('resize', () => {
  const m = $('plusMenu');
  if (m?.classList.contains('show')) positionPlusMenu();
});

// ── 拍照功能 ──
let _camOverlay = null;
let _camStream = null;
let _camUseNative = false;
let _camNativeTimer = null;
let _camFacing = 'environment';

function openCamera() {
  if (_camOverlay) _camOverlay.remove();
  _camFacing = 'environment';
  _camOverlay = document.createElement('div');
  _camOverlay.className = 'camera-overlay show';
  _camOverlay.innerHTML = `
    <div class="camera-preview">
      <video id="camVideo" autoplay playsinline muted></video>
      <img id="camImg" style="display:none">
    </div>
    <div class="camera-bar">
      <button class="cam-close-btn" onclick="closeCamera()">✕</button>
      <button class="cam-shutter-btn" onclick="capturePhoto()">📷</button>
      <button class="cam-flip-btn" onclick="flipCam()">🔄</button>
    </div>
  `;
  document.body.appendChild(_camOverlay);
  startCam();
}

async function startCam() {
  // 1) 先尝试 getUserMedia
  try {
    _camStream = await navigator.mediaDevices.getUserMedia({
      video: { facingMode: _camFacing, width: { ideal: 1280 }, height: { ideal: 960 } },
      audio: false
    });
    const vid = document.getElementById('camVideo');
    if (vid) {
      vid.srcObject = _camStream;
      vid.style.transform = _camFacing === 'user' ? 'scaleX(-1)' : 'none';
      vid.style.display = 'block';
      vid.play().catch(() => {});
    }
    const img = document.getElementById('camImg');
    if (img) img.style.display = 'none';
    _camUseNative = false;
    return;
  } catch (e) {
    console.warn('[Camera] getUserMedia failed:', e);
  }
  // 2) 回退到原生 CameraBridge
  if (window.AionCamera) {
    const facing = _camFacing === 'user' ? 'user' : 'environment';
    const ok = typeof window.AionCamera.startPhoto === 'function'
      ? window.AionCamera.startPhoto(facing)
      : window.AionCamera.start(facing);
    if (ok) {
      _camUseNative = true;
      const vid = document.getElementById('camVideo');
      const img = document.getElementById('camImg');
      if (vid) vid.style.display = 'none';
      if (img) {
        img.style.display = 'block';
        img.style.transform = _camFacing === 'user' ? 'scaleX(-1)' : 'none';
      }
      pollCamFrame();
      return;
    }
  }
  (typeof aionAlert === 'function' ? aionAlert : alert)('无法打开摄像头');
  closeCamera();
}

function pollCamFrame() {
  if (!_camUseNative || !window.AionCamera) return;
  const frame = window.AionCamera.getFrame();
  if (frame) {
    const img = document.getElementById('camImg');
    if (img) img.src = 'data:image/jpeg;base64,' + frame;
  }
  _camNativeTimer = requestAnimationFrame(pollCamFrame);
}

function stopCam() {
  if (_camNativeTimer) { cancelAnimationFrame(_camNativeTimer); _camNativeTimer = null; }
  if (_camUseNative && window.AionCamera) { window.AionCamera.stop(); _camUseNative = false; }
  if (_camStream) { _camStream.getTracks().forEach(t => t.stop()); _camStream = null; }
}

function closeCamera() {
  stopCam();
  if (_camOverlay) { _camOverlay.remove(); _camOverlay = null; }
}

async function flipCam() {
  _camFacing = _camFacing === 'environment' ? 'user' : 'environment';
  if (_camUseNative && window.AionCamera) {
    window.AionCamera.flip();
    const img = document.getElementById('camImg');
    if (img) img.style.transform = _camFacing === 'user' ? 'scaleX(-1)' : 'none';
  } else {
    stopCam();
    await startCam();
  }
}

async function capturePhoto() {
  let dataUrl = null;
  if (_camUseNative && window.AionCamera) {
    const b64 = window.AionCamera.capture();
    if (b64) dataUrl = 'data:image/jpeg;base64,' + b64;
  } else if (_camStream) {
    const videoEl = document.getElementById('camVideo');
    if (videoEl) {
      const canvas = document.createElement('canvas');
      canvas.width = videoEl.videoWidth || 640;
      canvas.height = videoEl.videoHeight || 480;
      const ctx = canvas.getContext('2d');
      ctx.drawImage(videoEl, 0, 0, canvas.width, canvas.height);
      dataUrl = canvas.toDataURL('image/jpeg', 0.9);
    }
  }
  if (!dataUrl) { (typeof aionAlert === 'function' ? aionAlert : alert)('拍照失败'); return; }
  closeCamera();
  // 转 blob 上传
  const resp = await fetch(dataUrl);
  const blob = await resp.blob();
  const photo = new File([blob], 'photo_' + Date.now() + '.jpg', { type: blob.type });
  try { await ChatImageUpload.add('/api/upload', photo, pendingAttachments, renderPreview); }
  catch (err) { (typeof aionAlert === 'function' ? aionAlert : alert)(err.message); }
}

// ── 语音消息播放 ──
let _voiceAudio = null;
function playVoiceMsg(el, url) {
  // 如果正在播放同一条，停止
  if (_voiceAudio && el.classList.contains('playing')) {
    _voiceAudio.pause(); _voiceAudio = null;
    el.classList.remove('playing');
    el.querySelector('.vb-play').textContent = '▶';
    return;
  }
  // 停止之前的播放
  document.querySelectorAll('.voice-bubble.playing').forEach(b => {
    b.classList.remove('playing');
    b.querySelector('.vb-play').textContent = '▶';
  });
  if (_voiceAudio) { _voiceAudio.pause(); _voiceAudio = null; }
  const audio = window.createAionVoiceMessageAudio?.(url) || new Audio(url);
  _voiceAudio = audio;
  window.LetterTheme?.bindAudio(el, audio);
  el.classList.add('playing');
  el.querySelector('.vb-play').textContent = '⏸';
  const reset = () => {
    if (_voiceAudio !== audio) return;
    el.classList.remove('playing');
    el.querySelector('.vb-play').textContent = '▶';
    _voiceAudio = null;
  };
  audio.onended = reset;
  const failed = () => {
    reset();
    if (window.AionOfflineChat?.isOffline?.() && typeof showToast === 'function') showToast('这条语音没有缓存在手机上');
  };
  audio.onerror = failed;
  audio.play().catch(failed);
}

function playVideoClip(el, url) {
  // 打开一个全屏视频播放器
  const overlay = document.createElement('div');
  overlay.style.cssText = 'position:fixed;top:0;left:0;width:100%;height:100%;background:rgba(0,0,0,0.9);z-index:99999;display:flex;align-items:center;justify-content:center;cursor:pointer';
  const video = document.createElement('video');
  video.src = url;
  video.controls = true;
  video.autoplay = true;
  video.style.cssText = 'max-width:90%;max-height:85%;border-radius:8px';
  overlay.appendChild(video);
  overlay.onclick = (e) => { if (e.target === overlay) { video.pause(); overlay.remove(); } };
  document.body.appendChild(overlay);
  video.play().catch(() => {});
}

// ── 语音消息录制模式 ──
let _voiceMode = false;
let _voiceRecording = false;
let _voiceMediaRecorder = null;
let _voiceStream = null;
let _voiceChunks = [];
let _voiceStartTime = 0;
let _voiceTimerInterval = null;
let _voiceOverlay = null;
let _voiceCancelled = false;
// Android 原生录音
let _voiceNativeChunks = [];
let _voiceUseNative = false;
let _voiceLocalSession = null;
let _voiceFinishing = false;
let _voiceTarget = null;

function toggleVoiceMode() {
  _voiceMode = !_voiceMode;
  const inputRow = $('inputRow');
  const voiceRow = $('voiceModeRow');
  if (_voiceMode) {
    inputRow.classList.add('voice-hidden');
    voiceRow.classList.add('active');
    _initVoiceHoldBtn();
  } else {
    inputRow.classList.remove('voice-hidden');
    voiceRow.classList.remove('active');
  }
}

function _initVoiceHoldBtn() {
  const btn = $('voiceHoldBtn');
  if (btn._voiceInited) return;
  btn._voiceInited = true;

  // 鼠标事件（PC端）
  btn.addEventListener('mousedown', e => { e.preventDefault(); _voiceStartRecord(e); });
  document.addEventListener('mousemove', e => { if (_voiceRecording) _voiceTrackPointer(e); });
  document.addEventListener('mouseup', e => { if (_voiceRecording) _voiceStopRecord(e); });

  // 触摸事件（手机端）
  btn.addEventListener('touchstart', e => { e.preventDefault(); _voiceStartRecord(e.touches[0]); }, {passive:false});
  document.addEventListener('touchmove', e => { if (_voiceRecording) _voiceTrackPointer(e.touches[0]); }, {passive:false});
  document.addEventListener('touchend', e => { if (_voiceRecording) _voiceStopRecord(e.changedTouches[0]); });
  document.addEventListener('touchcancel', e => { if (_voiceRecording) { _voiceCancelled = true; _voiceStopRecord(e.changedTouches?.[0]); } });
}

function stopPlaybackForVoiceRecord() {
  stopLiveTTSQueue();
  if (typeof replayAudio !== 'undefined' && replayAudio) {
    try { replayAudio.pause(); } catch (_) {}
    try { replayAudio.endSpeech?.(); } catch (_) {}
    try { replayAudio.src = ''; } catch (_) {}
  }
  if (typeof replayChunks !== 'undefined') replayChunks = [];
  if (typeof replayToken !== 'undefined') replayToken++;
  if (typeof replayDiscoverPromise !== 'undefined') replayDiscoverPromise = null;
  document.querySelectorAll('.tts-replay-btn.playing, .tts-replay-btn.synthesizing').forEach(b => {
    b.classList.remove('playing', 'synthesizing');
    b.title = '重听语音';
  });
  if (_voiceAudio) {
    try { _voiceAudio.pause(); } catch (_) {}
    _voiceAudio = null;
  }
  document.querySelectorAll('.voice-bubble.playing').forEach(b => {
    b.classList.remove('playing');
    const playEl = b.querySelector('.vb-play');
    if (playEl) playEl.textContent = '▶';
  });
}

async function _voiceStartRecord(evt) {
  if (_voiceRecording || _voiceFinishing || sending) return;
  stopPlaybackForVoiceRecord();
  _voiceRecording = true;
  _voiceCancelled = false;
  _voiceChunks = [];
  _voiceNativeChunks = [];
  _voiceStartTime = Date.now();
  _voiceTarget = currentConvId;

  // 创建录制浮层
  _voiceOverlay = document.createElement('div');
  _voiceOverlay.className = 'voice-record-overlay active';
  _voiceOverlay.innerHTML = `
    <div class="vr-bg"></div>
    <div class="vr-trash-zone" id="vrTrash">🗑️</div>
    <div class="vr-transcript" id="vrTranscript" hidden></div>
    <div class="vr-timer" id="vrTimer">0:00</div>
    <div class="vr-hint" id="vrHint">↑ 上滑取消</div>
  `;
  document.body.appendChild(_voiceOverlay);

  // 计时器
  _voiceTimerInterval = setInterval(() => {
    if (_voiceTarget !== (currentConvId)) { _voiceCleanup(); return; }
    const sec = Math.floor((Date.now() - _voiceStartTime) / 1000);
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    const timer = document.getElementById('vrTimer');
    if (timer) timer.textContent = `${m}:${String(s).padStart(2, '0')}`;
  }, 200);

  // 按钮状态
  $('voiceHoldBtn').classList.add('recording');
  $('voiceHoldBtn').textContent = '松开 发送';

  // 开始录音
  _voiceUseNative = false;

  if (window.AionLocalVoice?.enabled()) {
    const subtitle = document.getElementById('vrTranscript');
    subtitle.hidden = false;
    subtitle.textContent = '正在准备本地识别…';
    try {
      _voiceLocalSession = window.AionLocalVoice.start({
        onText: text => { subtitle.textContent = text || '正在听…'; subtitle.scrollTop = subtitle.scrollHeight; },
        onReady: () => { if (!subtitle.textContent || subtitle.textContent === '正在准备本地识别…') subtitle.textContent = '正在听…'; },
        onError: message => { _voiceCleanup(); (typeof aionAlert === 'function' ? aionAlert : alert)(message); },
        onCancel: () => _voiceCleanup()
      });
    } catch (e) { _voiceCleanup(); (typeof aionAlert === 'function' ? aionAlert : alert)(e.message || '本地识别启动失败'); }
    return;
  }

  try {
    _voiceStream = await navigator.mediaDevices.getUserMedia({ audio: true });
    _voiceMediaRecorder = new MediaRecorder(_voiceStream, { mimeType: _getVoiceMime() });
    _voiceMediaRecorder.ondataavailable = e => { if (e.data.size > 0) _voiceChunks.push(e.data); };
    _voiceMediaRecorder.start();
  } catch (e) {
    console.warn('[VoiceMsg] getUserMedia failed, trying native bridge:', e);
    // 回退到 Android 原生录音桥
    if (window.AionAudio) {
      _voiceUseNative = true;
      _voiceNativeChunks = [];
      window._voiceNativeOnChunk = (b64) => { _voiceNativeChunks.push(b64); };
      window.AionAudio.start();
    } else {
      (typeof aionAlert === 'function' ? aionAlert : alert)('无法访问麦克风');
      _voiceCleanup();
      return;
    }
  }
}

function _getVoiceMime() {
  if (MediaRecorder.isTypeSupported('audio/webm;codecs=opus')) return 'audio/webm;codecs=opus';
  if (MediaRecorder.isTypeSupported('audio/webm')) return 'audio/webm';
  if (MediaRecorder.isTypeSupported('audio/mp4')) return 'audio/mp4';
  return '';
}

function _voiceTrackPointer(evt) {
  const trash = document.getElementById('vrTrash');
  const hint = document.getElementById('vrHint');
  if (!trash) return;
  const trashRect = trash.getBoundingClientRect();
  const cx = trashRect.left + trashRect.width / 2;
  const cy = trashRect.top + trashRect.height / 2;
  const dist = Math.sqrt((evt.clientX - cx) ** 2 + (evt.clientY - cy) ** 2);
  if (dist < 60) {
    trash.classList.add('hover');
    if (hint) hint.textContent = '松开 取消';
    _voiceCancelled = true;
  } else {
    trash.classList.remove('hover');
    if (hint) hint.textContent = '↑ 上滑取消';
    _voiceCancelled = false;
  }
}

async function _voiceStopRecord(evt) {
  if (!_voiceRecording) return;
  _voiceRecording = false;
  const duration = (Date.now() - _voiceStartTime) / 1000;

  // 检查是否在垃圾桶区域
  if (evt) {
    const trash = document.getElementById('vrTrash');
    if (trash) {
      const trashRect = trash.getBoundingClientRect();
      const cx = trashRect.left + trashRect.width / 2;
      const cy = trashRect.top + trashRect.height / 2;
      const dist = Math.sqrt((evt.clientX - cx) ** 2 + (evt.clientY - cy) ** 2);
      if (dist < 60) _voiceCancelled = true;
    }
  }

  if (_voiceCancelled || duration < 0.5) {
    _voiceCleanup();
    return;
  }

  if (_voiceLocalSession) {
    const session = _voiceLocalSession;
    const targetId = _voiceTarget;
    _voiceFinishing = true;
    if (_voiceTimerInterval) { clearInterval(_voiceTimerInterval); _voiceTimerInterval = null; }
    const hint = document.getElementById('vrHint');
    if (hint) hint.textContent = '正在完成识别…';
    try {
      const result = await session.finish();
      _voiceCleanup();
      if (!result || targetId !== (currentConvId) || document.hidden || window.AionLocalVoice?.isVisible?.() === false) return;
      if (!result.text?.trim()) {
        if (typeof showToast === 'function') showToast('没有听清，请再说一次');
        else (typeof aionAlert === 'function' ? aionAlert : alert)('没有听清，请再说一次');
        return;
      }
      if (result.duration < 0.5) return;
      await _voiceSendMessage(window.AionLocalVoice.wavBlob(result.wav), result.duration, result.text.trim(), targetId);
    } finally { _voiceFinishing = false; }
    return;
  }

  let audioBlob;
  if (_voiceUseNative) {
    // Android 原生录音：PCM chunks → WAV
    if (window.AionAudio) window.AionAudio.stop();
    audioBlob = _buildWavFromNativeChunks(_voiceNativeChunks);
  } else {
    // MediaRecorder：等待停止并获取 blob
    if (_voiceMediaRecorder && _voiceMediaRecorder.state !== 'inactive') {
      audioBlob = await new Promise(resolve => {
        _voiceMediaRecorder.onstop = () => {
          resolve(new Blob(_voiceChunks, { type: _voiceMediaRecorder.mimeType || 'audio/webm' }));
        };
        _voiceMediaRecorder.stop();
      });
    }
  }

  _voiceCleanup();

  if (!audioBlob || audioBlob.size < 100) return;

  // 上传 + 转写 + 发送
  await _voiceSendMessage(audioBlob, duration);
}

function _voiceCleanup() {
  if (_voiceLocalSession) { _voiceLocalSession.cancel(); _voiceLocalSession = null; }
  if (_voiceTimerInterval) { clearInterval(_voiceTimerInterval); _voiceTimerInterval = null; }
  if (_voiceOverlay) { _voiceOverlay.remove(); _voiceOverlay = null; }
  if (_voiceStream) { _voiceStream.getTracks().forEach(t => t.stop()); _voiceStream = null; }
  if (_voiceMediaRecorder) { try { _voiceMediaRecorder.stop(); } catch {} _voiceMediaRecorder = null; }
  if (_voiceUseNative && window.AionAudio) { try { window.AionAudio.stop(); } catch {} }
  _voiceRecording = false;
  _voiceChunks = [];
  _voiceNativeChunks = [];
  const btn = $('voiceHoldBtn');
  if (btn) { btn.classList.remove('recording'); btn.textContent = '按住 说话'; }
}

function _buildWavFromNativeChunks(chunks) {
  // 将 base64 PCM 块合并为 WAV 文件
  let totalLen = 0;
  const bufs = chunks.map(b64 => {
    const bin = atob(b64);
    const buf = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) buf[i] = bin.charCodeAt(i);
    totalLen += buf.length;
    return buf;
  });
  // WAV header
  const sampleRate = 16000;
  const numChannels = 1;
  const bitsPerSample = 16;
  const header = new ArrayBuffer(44);
  const view = new DataView(header);
  const writeStr = (o, s) => { for (let i = 0; i < s.length; i++) view.setUint8(o + i, s.charCodeAt(i)); };
  writeStr(0, 'RIFF');
  view.setUint32(4, 36 + totalLen, true);
  writeStr(8, 'WAVE');
  writeStr(12, 'fmt ');
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, numChannels, true);
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * numChannels * bitsPerSample / 8, true);
  view.setUint16(32, numChannels * bitsPerSample / 8, true);
  view.setUint16(34, bitsPerSample, true);
  writeStr(36, 'data');
  view.setUint32(40, totalLen, true);
  const wavBuf = new Uint8Array(44 + totalLen);
  wavBuf.set(new Uint8Array(header), 0);
  let offset = 44;
  for (const buf of bufs) { wavBuf.set(buf, offset); offset += buf.length; }
  return new Blob([wavBuf], { type: 'audio/wav' });
}

async function _voiceSendMessage(audioBlob, duration, localTranscript = null, targetId = currentConvId) {
  if (!currentConvId || sending) return;

  // 1. 上传音频文件
  const ext = audioBlob.type.includes('wav') ? 'wav' : (audioBlob.type.includes('mp4') ? 'mp4' : 'webm');
  const fd = new FormData();
  fd.append('file', audioBlob, `voice_${Date.now()}.${ext}`);
  let uploadRes;
  try {
    const res = await fetch('/api/upload', { method: 'POST', body: fd });
    uploadRes = await res.json();
    if (uploadRes.error) { (typeof aionAlert === 'function' ? aionAlert : alert)(uploadRes.error); return; }
  } catch (e) {
    (typeof aionAlert === 'function' ? aionAlert : alert)('语音上传失败'); return;
  }

  // 2. 转写音频（失败自动重试一次）
  const fd2 = new FormData();
  fd2.append('file', audioBlob, `voice.${ext}`);
  let transcript = localTranscript == null ? '' : localTranscript;
  for (let _try = 0; localTranscript == null && _try < 2; _try++) {
    try {
      const body2 = _try === 0 ? fd2 : (() => { const f = new FormData(); f.append('file', audioBlob, `voice.${ext}`); return f; })();
      const res2 = await fetch('/api/voice/transcribe', { method: 'POST', body: body2 });
      const r2 = await res2.json();
      transcript = r2.text || '';
      if (transcript) break;
      console.warn(`[VoiceMsg] Transcribe attempt ${_try+1} returned empty, ${_try === 0 ? 'retrying...' : 'giving up'}`);
    } catch (e) {
      console.warn(`[VoiceMsg] Transcribe attempt ${_try+1} failed:`, e);
    }
  }

  if (targetId !== (currentConvId) || sending || document.hidden || window.AionLocalVoice?.isVisible?.() === false) return;
  if (typeof privateHistoryPager !== 'undefined' && privateHistoryPager?.hasNewer) {
    const ok = await privateHistoryPager.ensureLatestBeforeAction();
    if (!ok || targetId !== currentConvId || sending) return;
  }

  // 3. 构建语音附件
  const voiceAtt = {
    type: 'voice',
    url: uploadRes.url,
    duration: Math.round(duration * 10) / 10,
    transcript: transcript
  };

  // 4. 发送消息
  sending = true;
  _showStopBtn();

  const attachments = [voiceAtt];
  const tempUserMsg = { id: "temp_user", conv_id: currentConvId, role: "user", content: "", created_at: Date.now()/1000, attachments };
  upsertCurrentMessage(tempUserMsg);
  renderMessages();
  scrollBottom();

  const generation = _chatControl.begin(currentConvId);
  _abortController = generation.controller;
  try {
    const contextLimit = parseInt($("contextSlider").value) || 30;
    const temperature = parseFloat($("tempSlider").value);
    const maxTokens = _getMaxTokens();
    const res = await _chatControl.fetch(generation, `/api/conversations/${currentConvId}/send`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ content: "", rps_round_id: window.AionRps?.pendingRoundId() || "", context_limit: contextLimit, attachments, whisper_mode: whisperMode, temperature, max_tokens: maxTokens, tts_enabled: ttsEnabled, tts_voice: ttsVoiceId, client_id: _clientId }),
      signal: generation.controller.signal
    });
    // 复用和 send() 完全相同的 SSE 处理逻辑
    await _processSSEStream(res);
  } catch (err) {
    if (err.name !== 'AbortError') console.error('[VoiceMsg] Send error:', err);
  } finally {
    if (_chatControl.isCurrent(generation)) {
      sending = false;
      streamingAiId = null;
      _abortController = null;
      _showSendBtn();
      _chatControl.finish(generation);
    }
  }
}

// ── Android 原生录音桥回调 ──
// AudioBridge.java 会调用 _voiceNativeOnChunk(b64)
// 在 _voiceStartRecord 中设置 window._voiceNativeOnChunk 来接收 PCM chunks

function toggleMsgMenu(id) {
  const menu = document.getElementById('menu_' + id);
  const wasOpen = menu && menu.classList.contains('show');
  closeMsgMenus();
  if (!wasOpen && menu) menu.classList.add('show');
}
function closeMsgMenus() {
  document.querySelectorAll('.msg-menu.show').forEach(m => m.classList.remove('show'));
}
document.addEventListener('click', e => {
  if (e.target.closest?.('.msg-feedback-popover, .msg-reasoning-popover, .msg-feedback-btn')) return;
  closeMsgFeedbackPopover();
  closeMsgReasoningPopover();
});

document.addEventListener('click', () => {
  closeMsgMenus();
});

function autoResize(el) {
  el.style.height = "auto";
  el.style.height = Math.min(el.scrollHeight, 200) + "px";
}

const sidebarMobile = window.matchMedia("(max-width: 768px)");
let desktopSidebarHidden = localStorage.getItem("aion_desktop_sidebar_hidden") === "1";

function syncSidebarToggle() {
  document.body.classList.toggle("desktop-sidebar-hidden", !sidebarMobile.matches && desktopSidebarHidden);
  const expanded = sidebarMobile.matches ? $("sidebar").classList.contains("open") : !desktopSidebarHidden;
  const label = expanded ? "收起会话列表" : "展开会话列表";
  const toggle = $("sidebarToggle");
  toggle.setAttribute("aria-expanded", String(expanded));
  toggle.setAttribute("aria-label", label);
  toggle.title = label;
}

function toggleSidebar() {
  if (sidebarMobile.matches) {
    if ($("sidebar").classList.contains("open")) closeSidebar();
    else openSidebar();
    return;
  }
  desktopSidebarHidden = !desktopSidebarHidden;
  localStorage.setItem("aion_desktop_sidebar_hidden", desktopSidebarHidden ? "1" : "0");
  syncSidebarToggle();
}

function openSidebar() {
  $("sidebar").classList.add("open");
  $("overlay").classList.add("show");
  syncSidebarToggle();
}

function closeSidebar() {
  $("sidebar").classList.remove("open");
  $("overlay").classList.remove("show");
  syncSidebarToggle();
}

sidebarMobile.addEventListener("change", closeSidebar);
syncSidebarToggle();

// ── 设置/世界书/定位 → 已拆分为独立页面 ──

// ── 文件管理 ──
let fmCurrentConvId = null;

async function openFileManager() {
  $("fmList").style.display = "";
  $("fmEditor").style.display = "none";
  $("fileModal").classList.add("show");
  await loadFiles();
}

function closeFileManager() { $("fileModal").classList.remove("show"); }

async function loadFiles() {
  const files = await api("GET", "/api/files");
  $("fmFileList").innerHTML = files.length === 0
    ? '<div class="fm-empty">暂无文件，发送消息后自动生成</div>'
    : files.map(f => `
      <div class="fm-file-item" onclick="fmOpen('${f.conv_id}')">
        <span class="fm-title">${escHtml(f.filename)}</span>
        <span class="fm-size">${(f.size/1024).toFixed(1)}KB</span>
      </div>
    `).join("");
}

async function fmOpen(convId) {
  fmCurrentConvId = convId;
  const data = await api("GET", `/api/files/${convId}`);
  if (data.error) { (typeof aionAlert === 'function' ? aionAlert : alert)(data.error); return; }
  $("fmEditorTitle").textContent = "编辑: " + data.filename;
  $("fmContent").value = data.content;
  $("fmList").style.display = "none";
  $("fmEditor").style.display = "flex";
}

function fmBack() {
  $("fmList").style.display = "";
  $("fmEditor").style.display = "none";
}

async function fmSave() {
  if (!fmCurrentConvId) return;
  let res;
  try {
    res = await api("PUT", `/api/files/${fmCurrentConvId}`, { content: $("fmContent").value });
  } catch (error) {
    (typeof aionAlert === 'function' ? aionAlert : alert)(error.message || "保存失败，请稍后重试");
    return;
  }
  if (res.ok) {
    if (typeof showToast === 'function') showToast("保存成功，已同步到对话！");
    else (typeof aionAlert === 'function' ? aionAlert : alert)("保存成功，已同步到对话！");
    if (fmCurrentConvId === currentConvId) {
      setCurrentMessages(await api("GET", `/api/conversations/${currentConvId}/messages?limit=${MSG_PAGE_SIZE}`));
      hasMoreMessages = currentMessages.length >= MSG_PAGE_SIZE;
      renderMessages();
      conversations = await api("GET", "/api/conversations");
      renderConvList();
      const conv = conversations.find(c => c.id === currentConvId);
      if (conv) $("chatTitle").textContent = conv.title;
    }
    fmBack();
    await loadFiles();
  }
}

function startChatApp() {
  // Open the cached desktop before any chat API finishes. Explicit message
  // links still open their target conversation instead of being covered.
  if (!new URLSearchParams(location.search).has('conv') && window.__aionStartupPage !== '/chat') {
    openSubPage(window.__aionStartupPage || '/');
  }
  if (window.__aionStartupWhisper) openWhisper();
  return init().catch(e => console.warn('[chat] initialization failed:', e));
}

// ── 摄像头/监控日志/记忆库 → 已拆分为独立页面 ──

// ── 静音音频保活（阻止浏览器后台节流） ──
let _keepAliveCtx = null;
function startSilentKeepAlive() {
  try {
    if (_keepAliveCtx) return;
    _keepAliveCtx = new (window.AudioContext || window.webkitAudioContext)();
    const osc = _keepAliveCtx.createOscillator();
    const gain = _keepAliveCtx.createGain();
    gain.gain.value = 0;          // 完全静音
    osc.connect(gain);
    gain.connect(_keepAliveCtx.destination);
    osc.start();
    // 用户交互后 resume（Chrome 要求）
    const resume = () => { if (_keepAliveCtx.state === 'suspended') _keepAliveCtx.resume(); };
    document.addEventListener('click', resume, { once: true });
    document.addEventListener('keydown', resume, { once: true });
  } catch(e) { console.warn('keepalive audio failed:', e); }
}

// ── 系统通知（后台标签也能弹出） ──
function sendSystemNotification(title, body) {
  if (!('Notification' in window)) return;
  if (Notification.permission !== 'granted') return;
  try { new Notification(title, { body, icon: '/public/icon-192.png' }); } catch(e) {}
}

// 初始化 TTS
(function initTTS() {
  $('ttsToggle').checked = ttsEnabled;
  refreshTTSVoices();
})();

// ══════════════════════════════════════════════════
// ── 密语时刻：BLE 玩具控制 ──
// ══════════════════════════════════════════════════
const TOY_SERVICE_UUID = 0xEE01, TOY_WRITE_UUID = 0xEE03, TOY_NOTIFY_UUID = 0xEE02;
let toyDevice = null, toyServer = null, toyWriteChar = null, toyConnected = false;
let whisperMode = false;
let toyActivePreset = -1;

// 原生 BLE 回调（Android APK 的 BleBridge.java 通过 evaluateJavascript 调用）
// BLE 状态跨页面同步（BroadcastChannel）
const _bleCh = (typeof BroadcastChannel !== 'undefined') ? new BroadcastChannel('toy_ble_state') : null;
function _bleNotify(connected) { if (_bleCh) _bleCh.postMessage({ connected }); }
if (_bleCh) _bleCh.onmessage = function(ev) {
  toyConnected = !!ev.data.connected;
  toyUpdateUI();
  if (toyConnected) toyLog('已连接（来自聊天室）', 'wl-sys');
  else toyLog('已断开（来自聊天室）', 'wl-err');
};

window.hasDedicatedToyController = function() {
  return persistentSubPageFrames.has('/toys/sosexy');
};
const legacyToyEvents = new Set();
async function handleLegacyToyEvent(data) {
  if (!toyConnected || window.hasDedicatedToyController() || !data?.epoch || legacyToyEvents.has(data.msg_id)) return;
  legacyToyEvents.add(data.msg_id);
  if (legacyToyEvents.size > 512) legacyToyEvents.delete(legacyToyEvents.values().next().value);
  try {
    const response = await fetch('/api/toys/selection', {cache:'no-store'});
    if (!response.ok) return;
    const selected = await response.json();
    if (toyConnected && selected.active === 'sosexy' && selected.epoch === data.epoch) data.commands.forEach(c => toyExecCmd(c));
  } catch(error) { console.warn('旧玩具控制状态同步失败', error); }
}
window.stopAllToyControllers = async function() {
  for (const [path, frame] of persistentSubPageFrames) {
    if (path.startsWith('/toys/')) await frame.contentWindow?.stopAndDisconnectToy?.();
  }
  if (toyConnected) { toyStopAll(); window.AionBle?.disconnect(); toyConnected=false; toyUpdateUI(); }
};

function forwardSvakomNativeCallback(method, ...args) {
  // Android evaluates callbacks in the top-level /chat shell, not its iframe.
  let receiver;
  try {
    const profile = window.AionBle?.getProfile?.() || 'svakom';
    const path = '/toys/' + profile;
    const frame = persistentSubPageFrames.get(path) || activeSubPageFrame;
    const child = frame?.contentWindow;
    if (!child || child.location.origin !== location.origin
        || child.location.pathname !== path) return false;
    receiver = child.toyNativeBle;
  } catch (error) { return false; }
  if (typeof receiver?.[method] !== 'function') return false;
  receiver[method](...args);
  return true;
}
window.toyNativeBle = {
  onConnected(profile, name) {
    if (forwardSvakomNativeCallback('onConnected', profile, name)) return;
    toyConnected = true; toyUpdateUI(); toyLog('已连接 ♡', 'wl-sys'); _bleNotify(true);
  },
  onDisconnected() {
    if (forwardSvakomNativeCallback('onDisconnected')) return;
    toyConnected = false; toyUpdateUI(); toyLog('断开', 'wl-err'); _bleNotify(false);
  },
  onError(msg) {
    if (!forwardSvakomNativeCallback('onError', msg)) toyLog(msg, 'wl-err');
  },
  onLog(msg) {
    if (!forwardSvakomNativeCallback('onLog', msg)) toyLog(msg, 'wl-sys');
  },
  onNativeAction(action) { forwardSvakomNativeCallback('onNativeAction', action); }
};

const TOY_MOTORS = [
  { label:'震动', gearsSpec:'0001', modeSpec:'0002',
    modes:[{id:1,name:'全身酥麻'},{id:2,name:'渐入佳境'},{id:3,name:'循序渐进'},{id:4,name:'欢呼雀跃'}] },
  { label:'电流', gearsSpec:'0003', modeSpec:'0004',
    modes:[{id:1,name:'温柔涟漪'},{id:2,name:'娇舌搅动'},{id:3,name:'风驰快感'},{id:4,name:'浪潮不断'}] },
  { label:'吮吸', gearsSpec:'0007', modeSpec:'0008',
    modes:[{id:1,name:'连绵不绝'},{id:2,name:'深海暗涌'},{id:3,name:'爆裂冲刺'},{id:4,name:'浪潮不断'}] },
];
const TOY_PNAMES = ['微风轻拂','春水初生','暗流涌动','如梦似幻','情潮渐涨','烈焰焚身','极乐之巅','魂飞魄散','失控'];
const TOY_PICONS = ['🌸','💧','🌊','✨','🔥','💥','⚡','💀','🌀'];
const TOY_DEF_PRESETS = [
  { motors:[{on:0,mode:1,speed:10},{on:0,mode:1,speed:0},{on:1,mode:1,speed:10}] },
  { motors:[{on:0,mode:1,speed:20},{on:0,mode:1,speed:10},{on:1,mode:3,speed:20}] },
  { motors:[{on:0,mode:2,speed:30},{on:0,mode:1,speed:20},{on:1,mode:2,speed:30}] },
  { motors:[{on:0,mode:2,speed:45},{on:0,mode:2,speed:25},{on:1,mode:4,speed:40}] },
  { motors:[{on:0,mode:3,speed:60},{on:1,mode:2,speed:20},{on:1,mode:2,speed:50}] },
  { motors:[{on:1,mode:3,speed:10},{on:1,mode:3,speed:30},{on:1,mode:4,speed:60}] },
  { motors:[{on:1,mode:2,speed:20},{on:1,mode:4,speed:40},{on:1,mode:4,speed:80}] },
  { motors:[{on:1,mode:1,speed:30},{on:1,mode:3,speed:80},{on:1,mode:3,speed:100}] },
  { motors:[{on:1,mode:4,speed:40},{on:1,mode:3,speed:90},{on:1,mode:3,speed:100}] },
];

let toyPresets = [];
function toyLoadPresets() {
  try { const s = localStorage.getItem('sosexy_presets_v3'); if (s) { toyPresets = JSON.parse(s); return; } } catch(e) {}
  toyPresets = JSON.parse(JSON.stringify(TOY_DEF_PRESETS));
}
function toySavePresets() { localStorage.setItem('sosexy_presets_v3', JSON.stringify(toyPresets)); }

function toyLog(msg, cls='') {
  const a = $('toyLogArea'); if (!a) return;
  const d = document.createElement('div'); d.className = cls;
  d.textContent = `[${new Date().toLocaleTimeString('zh-CN',{hour12:false})}] ${msg}`;
  a.appendChild(d); a.scrollTop = a.scrollHeight;
}

function toyHexToBytes(h) { const b=[]; for(let i=0;i<h.length;i+=2) b.push(parseInt(h.substr(i,2),16)); return b; }
function toyToHex2(n) { return n.toString(16).padStart(2,'0'); }
function toyBuildDualCmd(s1,v1,s2,v2) { return '02'+s1+'11'+toyToHex2(v1)+s2+'11'+toyToHex2(v2); }
function toyBuildStopCmd() { return '03000111000003110000071100'; }
function toySleep(ms) { return new Promise(r => setTimeout(r, ms)); }

async function toySendData2(hexCmd) {
  // 原生 BLE 桥接（Android APK）
  if (window.AionBle && window.AionBle.isConnected()) {
    if (window.AionBle.getProfile?.() !== 'sosexy') return;
    toyLog('→ ' + hexCmd, 'wl-send');
    window.AionBle.sendData(hexCmd);
    return;
  }
  // Web Bluetooth（浏览器）
  if (!toyWriteChar) { toyLog('未连接','wl-err'); return; }
  const full = '00' + hexCmd;
  toyLog('→ ' + hexCmd, 'wl-send');
  const data = toyHexToBytes(full), chunks = [];
  for (let i = 0; i < data.length; i += 18) chunks.push(data.slice(i, i+18));
  const rnd = Math.floor(Math.random() * 255), pkts = [];
  for (let i = 0; i < chunks.length; i++) pkts.push([rnd, i+1, ...chunks[i]]);
  if (chunks.length > 0 && chunks[chunks.length-1].length === 18) pkts.push([rnd, chunks.length+1]);
  for (let i = 0; i < pkts.length; i++) {
    const p = new Uint8Array(pkts[i]);
    try {
      if (toyWriteChar.properties.write) await toyWriteChar.writeValueWithResponse(p);
      else await toyWriteChar.writeValueWithoutResponse(p);
    } catch(e) { toyLog('写入失败:'+e.message,'wl-err'); return; }
    if (pkts.length > 1 && i < pkts.length-1) await toySleep(30);
  }
}

async function toyApplyPreset(p) {
  for (let i = 0; i < 3; i++) {
    const m = p.motors[i], mo = TOY_MOTORS[i];
    await toySendData2(toyBuildDualCmd(mo.modeSpec, m.mode||1, mo.gearsSpec, m.on ? m.speed : 0));
    await toySleep(80);
  }
}

async function toyActivatePreset(idx) {
  toyActivePreset = idx; toyRenderGrid();
  const p = toyPresets[idx];
  toyLog('⚡ ' + TOY_PNAMES[idx], 'wl-sys');
  await toyApplyPreset(p);
}

function toyStopAll() {
  toyActivePreset = -1;
  toySendData2(toyBuildStopCmd());
  toyLog('⏹ 停止', 'wl-sys');
  toyRenderGrid();
}

// 处理 AI 发送的 [TOY:x] 指令
function toyExecCmd(cmd) {
  cmd = cmd.trim().toUpperCase();
  if (cmd === 'STOP' || cmd === '0') { toyStopAll(); return; }
  const n = parseInt(cmd);
  if (n >= 1 && n <= 9) { toyActivatePreset(n - 1); return; }
  toyLog('无效指令:' + cmd, 'wl-err');
}

function showToyCapsule(msgId, commands) {
  if (!msgId || !commands || !commands.length) return;
  const row = document.getElementById('m_' + msgId);
  if (!row) return;
  const msgBody = row.querySelector('.msg-body');
  if (!msgBody) return;
  commands.forEach(cmd => {
    const c = cmd.trim().toUpperCase();
    let label;
    if (c === 'STOP' || c === '0') label = '❤️ 停止';
    else { const n = parseInt(c); label = (n >= 1 && n <= 9) ? `❤️ ${TOY_PNAMES[n-1]}` : `❤️ ${cmd}`; }
    const pill = document.createElement('div');
    pill.className = 'toy-capsule';
    pill.textContent = label;
    msgBody.appendChild(pill);
  });
  scrollBottom();
}

function toyRenderGrid() {
  const g = $('toyPresetGrid'); if (!g) return;
  g.innerHTML = '';
  for (let i = 0; i < 9; i++) {
    const d = document.createElement('div');
    d.className = 'whisper-p-btn' + (i === toyActivePreset ? ' active' : '');
    d.innerHTML = `<span class="wp-icon">${TOY_PICONS[i]}</span><span class="wp-name">${TOY_PNAMES[i]}</span><button class="wp-edit" onclick="event.stopPropagation();toyOpenEditor(${i})">⚙</button>`;
    d.onclick = () => { if (toyConnected) toyActivatePreset(i); else toyLog('请先连接','wl-err'); };
    g.appendChild(d);
  }
}

async function toyToggleConnect() {
  if (toyConnected) { toyDisconnect(); return; }
  // 原生 BLE 桥接（Android APK）
  if (window.AionBle) { window.AionBle.connect(); return; }
  // Web Bluetooth（浏览器）
  if (!navigator.bluetooth) { toyLog('此浏览器不支持 Web Bluetooth','wl-err'); return; }
  try {
    toyLog('搜索中...', 'wl-sys');
    toyDevice = await navigator.bluetooth.requestDevice({ filters: [{ namePrefix: 'SOSEXY' }], optionalServices: [TOY_SERVICE_UUID] });
    toyLog(toyDevice.name || '已找到设备', 'wl-sys');
    toyDevice.addEventListener('gattserverdisconnected', () => { toyConnected = false; toyWriteChar = null; toyUpdateUI(); toyLog('断开','wl-err'); _bleNotify(false); });
    toyServer = await toyDevice.gatt.connect();
    const svc = await toyServer.getPrimaryService(TOY_SERVICE_UUID);
    toyWriteChar = await svc.getCharacteristic(TOY_WRITE_UUID);
    try {
      const notifyChar = await svc.getCharacteristic(TOY_NOTIFY_UUID);
      await notifyChar.startNotifications();
    } catch(e) {}
    toyConnected = true;
    toyUpdateUI();
    toyLog('已连接 ♡', 'wl-sys');
    _bleNotify(true);
  } catch(e) { toyLog('连接失败:'+e.message, 'wl-err'); }
}

function toyDisconnect() {
  toyStopAll();
  if (window.AionBle) {
    window.AionBle.disconnect();
  } else if (toyDevice && toyDevice.gatt.connected) {
    toyDevice.gatt.disconnect();
  }
  toyConnected = false; toyWriteChar = null;
  toyUpdateUI(); toyLog('已断开', 'wl-sys');
  _bleNotify(false);
}

function toyUpdateUI() {
  const dot = $('toyDot'), label = $('toyConnLabel'), btn = $('toyConnBtn');
  if (dot) { dot.className = 'whisper-dot ' + (toyConnected ? 'on' : 'off'); }
  if (label) { label.textContent = toyConnected ? (toyDevice?.name || '已连接') : '未连接'; }
  if (btn) { btn.textContent = toyConnected ? '断开' : '连接'; }
}

function openWhisper() {
  closeSidebar();
  // 检查原生 BLE 桥接的实际连接状态
  if (window.AionBle && typeof window.AionBle.isConnected === 'function') {
    toyConnected = window.AionBle.isConnected();
  }
  toyLoadPresets();
  toyRenderGrid();
  toyUpdateUI();
  $('whisperModeToggle').checked = whisperMode;
  $('whisperModal').classList.add('show');
}
function closeWhisper() { $('whisperModal').classList.remove('show'); }

// ── 预设编辑器 ──
function toyOpenEditor(idx) {
  const p = toyPresets[idx], isLoop = idx === 8;
  let h = `<h3>${TOY_PICONS[idx]} ${TOY_PNAMES[idx]}</h3>`;
  for (let mi = 0; mi < 3; mi++) {
    const ms = p.motors[mi], mo = TOY_MOTORS[mi];
    h += `<div class="toy-me-block"><div class="toy-me-head"><span>${mo.label}</span>
    <label class="toggle-switch" style="transform:scale(.8)"><input type="checkbox" id="teo${mi}" ${ms.on?'checked':''}><span class="toggle-slider"></span></label>
    </div><div class="toy-chip-row" id="tem${mi}">
    ${mo.modes.map(md => `<span class="toy-chip${md.id===ms.mode?' sel':''}" data-mid="${md.id}" onclick="toyESel(${mi},${md.id})">${md.name}</span>`).join('')}
    </div><div class="toy-ed-speed"><label>速度</label>
    <input type="range" min="0" max="100" value="${ms.speed}" id="tes${mi}" oninput="document.getElementById('tev${mi}').textContent=this.value">
    <span class="toy-ed-sv" id="tev${mi}">${ms.speed}</span></div></div>`;
  }
  if (isLoop) {
    h += `<div style="margin-top:6px"><div class="toy-me-head"><span>🌀 循环步骤</span></div><div id="toyLsc"></div>
    <button class="toy-add-step" onclick="toyAddLS()">+ 添加步骤</button></div>`;
  }
  h += `<div class="toy-sheet-btns"><button class="toy-sb-cancel" onclick="toyCloseEditor()">取消</button><button class="toy-sb-save" onclick="toySaveEd(${idx})">保存</button></div>`;
  $('toyEditContent').innerHTML = h;
  $('toyEditorOverlay').classList.add('show');
  if (isLoop) { window._toyLS = JSON.parse(JSON.stringify(p.loopSteps || [])); toyRenderLS(); }
}

function toyESel(mi, mid) {
  document.querySelectorAll(`#tem${mi} .toy-chip`).forEach(c => c.classList.toggle('sel', parseInt(c.dataset.mid) === mid));
}

function toyRenderLS() {
  const c = $('toyLsc'); if (!c) return;
  c.innerHTML = window._toyLS.map((s, i) => `<div class="toy-ls"><span class="sn">${i+1}</span>
  <select onchange="window._toyLS[${i}].presetIdx=+this.value">${[0,1,2,3,4,5,6,7].map(j => `<option value="${j}"${s.presetIdx===j?' selected':''}>${j+1}.${TOY_PNAMES[j]}</option>`).join('')}</select>
  <input type="number" min="1" max="60" value="${s.durationSec}" onchange="window._toyLS[${i}].durationSec=+this.value||3">s
  <button class="del" onclick="window._toyLS.splice(${i},1);toyRenderLS()">×</button></div>`).join('');
}

function toyAddLS() { window._toyLS.push({ presetIdx: 0, durationSec: 3 }); toyRenderLS(); }

function toySaveEd(idx) {
  const p = toyPresets[idx];
  for (let mi = 0; mi < 3; mi++) {
    p.motors[mi].on = document.getElementById(`teo${mi}`).checked ? 1 : 0;
    const sc = document.querySelector(`#tem${mi} .toy-chip.sel`);
    if (sc) p.motors[mi].mode = parseInt(sc.dataset.mid);
    p.motors[mi].speed = parseInt(document.getElementById(`tes${mi}`).value);
  }
  if (idx === 8) p.loopSteps = window._toyLS.filter(s => s.durationSec > 0);
  toySavePresets(); toyCloseEditor(); toyRenderGrid();
  toyLog(`预设${idx+1}已保存`, 'wl-sys');
}

function toyCloseEditor() { $('toyEditorOverlay').classList.remove('show'); }

function onWhisperModeChange() {
  whisperMode = $('whisperModeToggle').checked;
  toyLog(whisperMode ? '🔮 密语模式已开启' : '🔮 密语模式已关闭', 'wl-sys');
}

// URL 参数检查：从主页点击密语时刻跳转
(function checkWhisperParam() {
  const params = new URLSearchParams(location.search);
  if (params.get('whisper') === '1') {
    setTimeout(() => openWhisper(), 500);
    history.replaceState(null, '', '/chat');
  }
})();

// ── 子页面 iframe 浮层逻辑 ──
let currentSubPage = null;
window.getCurrentConversationId = function() { return currentConvId || ''; };
const _subPageNames = {'/':'主页','/settings':'设置','/memory':'记忆库','/memory-mailbox':'记忆信箱','/rooms':'私人空间','/diary':'私人空间','/river':'河','/worldbook':'世界书','/schedule':'日程','/camera':'摄像头','/monitor-logs':'监控日志','/location':'定位','/heart-whispers':'心语','/wishes':'许愿池','/playground':'娱乐室','/playground/explore':'去外面逛逛','/billiards':'台球室','/spicy-board':'棋盘室','/study':'书房','/reading':'共读室','/reading-classic':'陪伴阅读'};
function parseSubPageColor(value) {
  if (!value || value === 'transparent') return null;
  const hexMatch = value.trim().match(/^#([0-9a-f]{3}|[0-9a-f]{6})$/i);
  if (hexMatch) {
    const hex = hexMatch[1].length === 3 ? hexMatch[1].split('').map(part => part + part).join('') : hexMatch[1];
    return { red: parseInt(hex.slice(0, 2), 16), green: parseInt(hex.slice(2, 4), 16), blue: parseInt(hex.slice(4, 6), 16), alpha: 1 };
  }
  const rgbMatch = value.match(/rgba?\(([^)]+)\)/i);
  if (!rgbMatch) return null;
  const parts = rgbMatch[1].split(/[\s,\/]+/).filter(Boolean).map(Number);
  if (parts.length < 3) return null;
  return { red: parts[0], green: parts[1], blue: parts[2], alpha: parts.length > 3 ? parts[3] : 1 };
}
function isSubPageLightColor(value) {
  const color = parseSubPageColor(value);
  if (!color || color.alpha <= 0.05) return true;
  return ((color.red * 299) + (color.green * 587) + (color.blue * 114)) / 1000 > 150;
}
function subPageColorToRgbString(color) {
  return `rgb(${Math.round(color.red)}, ${Math.round(color.green)}, ${Math.round(color.blue)})`;
}
function getSolidSubPageColor(foregroundValue, backgroundValue) {
  const foreground = parseSubPageColor(foregroundValue);
  const background = parseSubPageColor(backgroundValue) || parseSubPageColor('#fff9f5');
  if (!foreground || foreground.alpha <= 0.05) return subPageColorToRgbString(background);
  if (foreground.alpha >= 0.98) return subPageColorToRgbString(foreground);
  const alpha = foreground.alpha;
  return subPageColorToRgbString({
    red: foreground.red * alpha + background.red * (1 - alpha),
    green: foreground.green * alpha + background.green * (1 - alpha),
    blue: foreground.blue * alpha + background.blue * (1 - alpha)
  });
}
function getSubPageThemeChromeColors() {
  const theme = localStorage.getItem('aion_chat_theme') || document.body.dataset.theme || 'dark';
  return theme === 'light'
    ? { safe: '#eef3ff', frame: '#eef3ff', style: 'light' }
    : { safe: '#050923', frame: '#03061c', style: 'dark' };
}
function applySubPageThemeChrome() {
  const ov = $('subPageOverlay');
  const colors = getSubPageThemeChromeColors();
  ov.style.setProperty('--subpage-safe-bg', colors.safe);
  ov.style.setProperty('--subpage-frame-bg', colors.frame);
  if (window.AionStatusBar) window.AionStatusBar.setBarStyle(colors.style);
}
function resetSubPageChrome() {
  applySubPageThemeChrome();
}
function syncSubPageChromeFromFrame(frame = activeSubPageFrame) {
  if (!frame || frame !== activeSubPageFrame) return;
  const ov = $('subPageOverlay');
  let doc;
  try { doc = frame.contentDocument; } catch(e) { return; }
  if (!doc || !doc.body || doc.URL === 'about:blank') return;
  const frameWindow = frame.contentWindow;
  // 父页先切主题，iframe 稍后才收到 storage；以子页已应用的样式为准。
  frameWindow.addEventListener('storage', onSubPageThemeStorage);
  frameWindow.addEventListener('aion-theme-applied', scheduleSubPageChromeSync);
  const rootStyle = frameWindow.getComputedStyle(doc.documentElement);
  const bodyStyle = frameWindow.getComputedStyle(doc.body);
  const topBar = doc.querySelector('.top-bar, .chat-header');
  const topBarColor = topBar ? frameWindow.getComputedStyle(topBar).backgroundColor : '';
  const rootBg = bodyStyle.getPropertyValue('--bg').trim() || rootStyle.getPropertyValue('--bg').trim();
  const bodyBg = bodyStyle.backgroundColor;
  const pageBg = rootBg || bodyBg || '#fff9f5';
  // 图片顶沿不能从透明顶栏推断；有指定纸色时优先用它，普通页沿用顶栏合成。
  const edge = bodyStyle.getPropertyValue('--aion-safe-bg').trim();
  const safeColor = getSolidSubPageColor(edge || topBarColor, pageBg);
  ov.style.setProperty('--subpage-safe-bg', safeColor);
  ov.style.setProperty('--subpage-frame-bg', pageBg);
  if (window.AionStatusBar) window.AionStatusBar.setBarStyle(isSubPageLightColor(safeColor) ? 'light' : 'dark');
}
// 折叠、切换主题后等子页的媒体查询与主题样式生效。
function onSubPageThemeStorage(event) {
  if (event.key === 'aion_chat_theme') scheduleSubPageChromeSync();
}
function scheduleSubPageChromeSync() {
  requestAnimationFrame(() => syncSubPageChromeFromFrame());
}
window.addEventListener('resize', scheduleSubPageChromeSync);
window.addEventListener('pageshow', scheduleSubPageChromeSync);
function syncSubPageMode(url) {
  const path = (() => {
    try { return new URL(url, location.origin).pathname; } catch(e) { return url || ''; }
  })();
  try { window.AionFloatingChat?.setVisiblePage?.(path); } catch(e) {}
  const isHome = path === '/';
  const isImmersive = ['/wishes', '/texas-holdem', '/liars-dice'].includes(path);
  const ov = $('subPageOverlay');
  ov.classList.remove('album-viewing');
  ov.classList.toggle('home-subpage', isHome);
  ov.classList.toggle('immersive-subpage', isImmersive);
  ov.classList.toggle('desktop-flush-subpage', /^\/(chatroom|hearttree|seeky)\/?$/.test(path));
  if (isHome) resetSubPageChrome();
  else applySubPageThemeChrome();
  $('subPageTitle').textContent = _subPageNames[path] || '';
  if (window.AionStatusBar) {
    if (isHome) applyAionTheme(localStorage.getItem('aion_chat_theme') || document.body.dataset.theme || 'dark');
    else window.AionStatusBar.setBarStyle(getSubPageThemeChromeColors().style);
  }
}
const persistentSubPageFrames = new Map();
let transientSubPageFrame = $('subPageFrame');
let activeSubPageFrame = null;
// Browsers have no Android lifecycle callback; use their actual visibility.
let _aionAppForeground = !navigator.userAgent.includes('AionChatApp') && !document.hidden;
let _aionPhoneCameraCaptureActive = false;

function notifySubPageLifecycle(frame, visible) {
  if (!frame || !frame.contentWindow) return;
  frame.dataset.aionSubPageVisible = visible ? '1' : '0';
  try {
    frame.contentWindow.onAionSubPageVisibilityChanged?.(!!visible);
    frame.contentWindow.onAionAppForegroundChanged?.(_aionAppForeground);
    frame.contentWindow.onAionPhoneCameraCaptureState?.(
      _aionPhoneCameraCaptureActive);
  } catch(e) {}
}

window.onAionAppForegroundChanged = function(active) {
  _aionAppForeground = !!active;
  _sendTTSState();
  notifySubPageLifecycle(activeSubPageFrame, !!activeSubPageFrame);
};

document.addEventListener('visibilitychange', () => {
  if (!navigator.userAgent.includes('AionChatApp')) {
    window.onAionAppForegroundChanged(!document.hidden);
  }
});

window.onAionPhoneCameraCaptureState = function(active) {
  _aionPhoneCameraCaptureActive = !!active;
  notifySubPageLifecycle(activeSubPageFrame, !!activeSubPageFrame);
};

function subPagePath(url) {
  try { return new URL(url, location.origin).pathname; } catch(e) { return url || ''; }
}

function subPageFrameKey(url) {
  const target = new URL(url, location.origin);
  return target.pathname === '/chatroom' && target.searchParams.get('view') === 'lumi'
    ? '/chatroom?view=lumi' : target.pathname;
}

function shouldNavigatePersistentSubPage(frame, url) {
  try {
    const requested = new URL(url, location.origin);
    if (frame.dataset.navigationFailed === '1') return true;
    if (frame.dataset.startupFrame === '1' && frame.src === requested.href) {
      delete frame.dataset.startupFrame;
      return false;
    }
    // Reopening a page whose first request is still pending must not restart it.
    if (frame.dataset.navigationPending === '1' && frame.src === requested.href) return false;
    // Plain app launches keep the preserved page state. Explicit route params
    // (for example, a global-search message anchor) must navigate the frame.
    let current;
    try {
      current = new URL(frame.contentWindow.location.href, location.origin);
    } catch(e) {
      current = new URL(frame.src || 'about:blank', location.origin);
    }
    // An old in-frame link may have replaced the preserved app with another page.
    if (subPageFrameKey(current.href) !== subPageFrameKey(requested.href)) return true;
    // 临时旧主页和默认主页共用 /，不能让旧帧绕过设备的手账偏好。
    if (requested.pathname === '/' && requested.searchParams.get('classic') !== '1'
        && (current.searchParams.get('classic') === '1'
          || frame.contentWindow.AION_HOME_STYLE?.resolve() === 'journal')) return true;
    if (!requested.search && !requested.hash) return false;
    return current.search !== requested.search
      || current.hash !== requested.hash;
  } catch(e) {
    return false;
  }
}

function isPersistentSubPage(url) {
  const path = subPagePath(url);
  return path === '/' || path === '/chatroom' || path === '/health' || path === '/music-station'
    || ['/toys/svakom','/toys/ankni','/toys/sosexy'].includes(path) || path === '/memory' || path === '/family-dynamics';
}

function syncHealthRingPageVisibility() {
  const overlay = $('subPageOverlay');
  const visible = !!(overlay
    && overlay.classList.contains('show')
    && activeSubPageFrame
    && subPagePath(currentSubPage) === '/health');
  try {
    if (window.AionRingBle
        && typeof window.AionRingBle.setHealthPageVisible === 'function') {
      window.AionRingBle.setHealthPageVisible(visible);
    }
  } catch(e) {}
}

function attachSubPageFrameLoad(frame) {
  frame.addEventListener('load', () => {
    try { if (frame.contentWindow.location.href === 'about:blank') return; } catch (_) {}
    notifySubPageLifecycle(frame, frame === activeSubPageFrame);
    if (frame !== activeSubPageFrame || !frame.src || frame.src === 'about:blank') return;
    requestAnimationFrame(() => {
      if (frame !== activeSubPageFrame) return;
      try { syncSubPageMode(frame.contentWindow.location.href); }
      catch(e) { syncSubPageMode(frame.src); }
      syncSubPageChromeFromFrame(frame);
    });
  });
}

function replaceSubPageFrame(frame) {
  notifySubPageLifecycle(frame, false);
  const replacement = frame.cloneNode(false);
  replacement.removeAttribute('src');
  replacement.style.visibility = 'hidden';
  delete replacement.dataset.navigationReady;
  delete replacement.dataset.navigationFailed;
  delete replacement.dataset.startupFrame;
  frame.replaceWith(replacement);
  attachSubPageFrameLoad(replacement);
  return replacement;
}

// 记录"从哪个子页跳进来的"：返回时回到来源页，而不是一律回旧主页。
// 只有显式调用 openSubPageFrom / openChatFromSubPage 的页面才会设置它；
// 一旦离开当时那个目标页（继续往里跳），提示作废，回到原有行为。
let _subPageReturnTo = '';
let _subPageReturnVia = '';
function openSubPageFrom(sourceUrl, url) {
  const from = subPagePath(sourceUrl || '');
  const to = subPagePath(url);
  if (from && from !== '/' && to !== from) {
    _subPageReturnTo = sourceUrl;
    _subPageReturnVia = to;
  } else {
    _subPageReturnTo = '';
    _subPageReturnVia = '';
  }
  openSubPage(url);
}
function openChatFromSubPage(sourceUrl) {
  const from = subPagePath(sourceUrl || '');
  _subPageReturnTo = from && from !== '/' ? sourceUrl : '';
  _subPageReturnVia = '/chat';
  closeSubPage();
}
function takeSubPageReturnTo() {
  if (!_subPageReturnTo) return '';
  const current = currentSubPage ? subPagePath(currentSubPage) : '/chat';
  const target = _subPageReturnTo;
  const via = _subPageReturnVia;
  _subPageReturnTo = '';
  _subPageReturnVia = '';
  return current === via ? target : '';
}

function getSubPageFrame(url) {
  const path = subPagePath(url);
  if (!isPersistentSubPage(path)) {
    // 仅允许提供下载功能的子页面下载文件。
    if (['/album', '/theater', '/song-library'].includes(path)) transientSubPageFrame.sandbox.add('allow-downloads');
    else transientSubPageFrame.sandbox.remove('allow-downloads');
    if (transientSubPageFrame.dataset.startupFrame === '1'
        && transientSubPageFrame.src === new URL(url, location.origin).href) {
      delete transientSubPageFrame.dataset.startupFrame;
    } else {
      transientSubPageFrame = replaceSubPageFrame(transientSubPageFrame);
      transientSubPageFrame.dataset.pendingSrc = url;
    }
    return transientSubPageFrame;
  }
  const key = subPageFrameKey(url);
  let frame = persistentSubPageFrames.get(key);
  if (!frame) {
    frame = document.createElement('iframe');
    frame.className = 'sub-page-frame';
    frame.setAttribute('sandbox', 'allow-same-origin allow-scripts allow-forms allow-popups allow-modals');
    if (path === '/theater') frame.sandbox.add('allow-downloads');
    frame.setAttribute('allow', path.startsWith('/toys/') ? 'autoplay; bluetooth' : 'autoplay');
    frame.dataset.persistentPath = path;
    attachSubPageFrameLoad(frame);
    $('subPageFrames').appendChild(frame);
    persistentSubPageFrames.set(key, frame);
    frame.dataset.pendingSrc = url;
  } else if (shouldNavigatePersistentSubPage(frame, url)) {
    frame = replaceSubPageFrame(frame);
    persistentSubPageFrames.set(key, frame);
    frame.dataset.pendingSrc = url;
  }
  return frame;
}

const initialDesktopFrame = document.querySelector('iframe[data-startup-frame="1"]');
if (initialDesktopFrame) {
  const path = initialDesktopFrame.dataset.startupPath || '/';
  if (isPersistentSubPage(path)) {
    persistentSubPageFrames.set(subPageFrameKey(initialDesktopFrame.src || path), initialDesktopFrame);
    attachSubPageFrameLoad(initialDesktopFrame);
  } else {
    transientSubPageFrame.remove();
    transientSubPageFrame = initialDesktopFrame;
    transientSubPageFrame.id = 'subPageFrame';
  }
}
attachSubPageFrameLoad(transientSubPageFrame);

function rememberToyReturnPage(url) {
  if (!/^\/(?:toys(?:\/|$)|whisper$)/.test(subPagePath(url))) return;
  if (currentSubPage && /^\/(?:toys(?:\/|$)|whisper$)/.test(subPagePath(currentSubPage))) return;
  const startupReturn = !window.__toyReturnPage && new URLSearchParams(location.search).get('toyReturn');
  window.__toyReturnPage = currentSubPage || startupReturn || '/chat';
}

function returnFromToyControls() {
  const requested = window.__toyReturnPage || new URLSearchParams(location.search).get('toyReturn') || '/';
  let target = '/';
  try {
    const url = new URL(requested, location.origin);
    if (url.origin === location.origin && ['/', '/chat', '/chatroom'].includes(url.pathname)) {
      target = url.pathname + url.search;
    }
  } catch (_) {}
  // Reuse the retained chat and toy frames; going back must not disconnect BLE.
  if (subPagePath(target) === '/chat') closeSubPage();
  else openSubPage(target);
}

function closeSubPageFromHeader() {
  if (currentSubPage && /^\/(?:toys(?:\/|$)|whisper$)/.test(subPagePath(currentSubPage))) {
    returnFromToyControls();
    return;
  }
  const returnTo = takeSubPageReturnTo();
  if (returnTo) { openSubPage(returnTo); return; }
  closeSubPage();
}

function openSubPage(url) {
  if (subPagePath(url) === '/') {
    _subPageReturnTo = '';
    _subPageReturnVia = '';
  }
  rememberToyReturnPage(url);
  closeSidebar();
  const frame = getSubPageFrame(url);
  // 启动帧可能已从 / 跳转到手账；按实际页面恢复安全区，不能再套旧主页的零边距。
  const ready = frame.dataset.navigationReady === '1';
  syncSubPageMode((ready && frame.contentDocument?.URL) || url);
  if (activeSubPageFrame && activeSubPageFrame !== frame) {
    if (activeSubPageFrame === transientSubPageFrame) {
      // Dispose of the old document on back/home, not on the next launch.
      // WebView must not keep its rendered surface while the next app downloads.
      transientSubPageFrame = replaceSubPageFrame(transientSubPageFrame);
    } else {
      notifySubPageLifecycle(activeSubPageFrame, false);
    }
  }
  document.querySelectorAll('.sub-page-frame').forEach(item => {
    item.style.display = item === frame ? 'block' : 'none';
  });
  activeSubPageFrame = frame;
  window.AionSubPageNavigation.show(frame);
  if (frame.dataset.pendingSrc) {
    const pendingSrc = frame.dataset.pendingSrc;
    delete frame.dataset.pendingSrc;
    frame.src = pendingSrc;
  }
  notifySubPageLifecycle(frame, true);
  if (subPagePath(url) === '/') {
    try {
      frame.contentDocument?.getElementById('screen')?.classList.remove('navigating');
    } catch(e) {}
  }
  $('subPageOverlay').classList.add('show');
  currentSubPage = url;
  // 已驻留的子页再次显示时不会触发 load。
  if (ready) syncSubPageChromeFromFrame(frame);
  syncHealthRingPageVisibility();
}
function closeSubPage(skipReload = false) {
  const ov = $('subPageOverlay');
  if (!ov.classList.contains('show')) return;
  ov.classList.remove('show');
  privateMessageReadCheck?.();
  ov.classList.remove('home-subpage');
  ov.classList.remove('immersive-subpage');
  ov.classList.remove('desktop-flush-subpage');
  window.AionSubPageNavigation.hide();
  notifySubPageLifecycle(activeSubPageFrame, false);
  if (activeSubPageFrame === transientSubPageFrame) {
    delete transientSubPageFrame.dataset.navigationReady;
    transientSubPageFrame.src = 'about:blank';
  }
  if (activeSubPageFrame) activeSubPageFrame.style.display = 'none';
  activeSubPageFrame = null;
  currentSubPage = null;
  try { window.AionFloatingChat?.setVisiblePage?.('/chat'); } catch(e) {}
  syncHealthRingPageVisibility();
  applyAionTheme(localStorage.getItem('aion_chat_theme') || document.body.dataset.theme || 'dark');
  // 回到聊天页后重新加载消息列表（拿到后台生成完成的新消息）
  if (!skipReload && currentConvId) {
    refreshCurrentConversationFromServer();
  }
  window.consumeForwardedMemoryDraft?.();
}
// 导航到 Home（从任何功能页返回 Home）
function navigateToHome() {
  const returnTo = takeSubPageReturnTo();
  if (returnTo) { openSubPage(returnTo); return; }
  const path = (() => {
    try { return new URL(currentSubPage || '', location.origin).pathname; } catch(e) { return currentSubPage || ''; }
  })();
  if (path === '/') return; // 已经在 Home
  openSubPage('/');
}
function closeTopAionModalDialog() {
  const dialogs = document.querySelectorAll?.('dialog.aion-modal-dialog');
  if (!dialogs || !dialogs.length) return false;
  for (let i = dialogs.length - 1; i >= 0; i--) {
    const dialog = dialogs[i];
    const isOpen = dialog && (dialog.open || dialog.hasAttribute?.('open'));
    if (!isOpen) continue;
    // 复用 aion-dialog.js 原生 cancel 监听，确保对应的 Promise 正常 resolve
    if (typeof Event === 'function' && typeof dialog.dispatchEvent === 'function') {
      dialog.dispatchEvent(new Event('cancel', { cancelable: true }));
    }
    if (dialog.isConnected !== false && (dialog.open || dialog.hasAttribute?.('open'))) {
      const btn = dialog.querySelector?.('.aion-modal-btn-cancel, .aion-modal-btn-confirm');
      if (btn && typeof btn.click === 'function') btn.click();
    }
    return true;
  }
  return false;
}

function closeTopPrivateOverlay() {
  if (document.querySelector('.image-save-menu-overlay')) { closeImageSaveMenu(); return true; }
  if (closeTopAionModalDialog()) return true;
  if (typeof _camOverlay !== 'undefined' && _camOverlay) { closeCamera(); return true; }
  if (document.getElementById('generatedSongPlayerOverlay')) { closeGeneratedSongPlayer(); return true; }
  const emberPopover = document.querySelector('.ember-header-popover:not([hidden])');
  if (emberPopover) {
    emberPopover.hidden = true;
    document.querySelector('.ember-header-more-btn')?.setAttribute('aria-expanded', 'false');
    return true;
  }
  if (document.querySelector('.msg-menu.show')) { closeMsgMenus(); return true; }
  if (typeof msgFeedbackPopover !== 'undefined' && msgFeedbackPopover) { closeMsgFeedbackPopover(); return true; }
  if (typeof msgReasoningPopover !== 'undefined' && msgReasoningPopover) { closeMsgReasoningPopover(); return true; }
  if ($('plusMenu')?.classList.contains('show')) { closePlusMenu(); return true; }
  if ($('transferDialogOverlay')?.classList.contains('show')) { closeTransferDialog(); return true; }
  if ($('walletPanelOverlay')?.classList.contains('show')) { closeWalletPanel(); return true; }
  if ($('toyEditorOverlay')?.classList.contains('show')) { toyCloseEditor(); return true; }
  if ($('intimacyPreviewModal')?.classList.contains('show')) { closeIntimacyPreview(); return true; }
  if ($('whisperModal')?.classList.contains('show')) { closeWhisper(); return true; }
  if ($('starredModal')?.classList.contains('show')) { closeStarredPanel(); return true; }
  if ($('fileModal')?.classList.contains('show')) { closeFileManager(); return true; }
  if ($('sysLogModal')?.classList.contains('show')) { closeSystemLog(); return true; }
  if (typeof privateSidebarSearch !== 'undefined' && privateSidebarSearch?.isOpen?.()) {
    privateSidebarSearch.close();
    return true;
  }
  if (typeof sidebarMobile !== 'undefined' && sidebarMobile?.matches && $('sidebar')?.classList.contains('open')) {
    closeSidebar();
    return true;
  }
  return false;
}

// Android 原生返回键回调
function handleNativeBack() {
  if (window.AionImageViewer?.close()) return 'handled';
  const ov = $('subPageOverlay');
  if (ov && ov.classList.contains('show')) {
    try { if (activeSubPageFrame?.contentWindow?.AionImageViewer?.close()) return 'handled'; } catch(e) {}
    try { if (activeSubPageFrame?.contentWindow?.handleAionBack?.()) return 'handled'; } catch(e) {}
    const path = (() => {
      try { return new URL(currentSubPage || '', location.origin).pathname; } catch(e) { return currentSubPage || ''; }
    })();
    if (path === '/') {
      // 在 Home → 弹对话框
      return 'dialog';
    }
    if (/^\/(?:toys(?:\/|$)|whisper$)/.test(path)) {
      returnFromToyControls();
      return 'handled';
    }
    // 在其他功能页 → 回到 Home
    if (path === '/taobao') {
      try { if (activeSubPageFrame?.contentWindow?.handleTaobaoBack?.()) return 'handled'; } catch(e) {}
    }
    if (path === '/album') {
      try { if (activeSubPageFrame?.contentWindow?.handleAlbumBack?.()) return 'handled'; } catch(e) {}
    }
    if (path === '/lounge-board' || path.startsWith('/lounge-board/')) {
      try { if (activeSubPageFrame?.contentWindow?.handleLoungeBoardBack?.()) return 'handled'; } catch(e) {}
    }
    navigateToHome();
    return 'handled';
  }
  // 私聊主界面先关闭最上层弹层/菜单/侧边抽屉，再返回 Home
  if (closeTopPrivateOverlay()) return 'handled';
  // 无浮层（Chat 聊天界面）→ 打开 Home
  const returnTo = takeSubPageReturnTo();
  if (returnTo) { openSubPage(returnTo); return 'handled'; }
  openSubPage('/');
  return 'handled';
}
window.addEventListener('popstate', function(e) {
  // 保留 popstate 以防浏览器产生历史条目，统一导航到 Home 或关闭
  if ($('subPageOverlay').classList.contains('show')) {
    const path = (() => {
      try { return new URL(currentSubPage || '', location.origin).pathname; } catch(e) { return currentSubPage || ''; }
    })();
    if (path === '/lounge-board' || path.startsWith('/lounge-board/')) {
      try { if (activeSubPageFrame?.contentWindow?.handleLoungeBoardBack?.()) return; } catch(e) {}
    }
    if (/^\/(?:toys(?:\/|$)|whisper$)/.test(path)) returnFromToyControls();
    else if (path !== '/') navigateToHome();
    else closeSubPage();
  }
});

// ── 转账弹窗 ──
function openTransferDialog() {
  const aiName = (worldBook && worldBook.ai_name) || 'AI';
  $('transferDialogTitle').textContent = `给【${aiName}】转账`;
  $('transferAmountInput').value = '';
  $('transferDialogOverlay').classList.add('show');
  setTimeout(() => $('transferAmountInput').focus(), 100);
}
function closeTransferDialog() {
  $('transferDialogOverlay').classList.remove('show');
}
function confirmTransfer() {
  const val = $('transferAmountInput').value.trim();
  if (!val || isNaN(Number(val)) || Number(val) === 0) return;
  const n = Number(val);
  const tag = `[转账：${n}元]`;
  const input = $('input');
  const cur = input.value;
  input.value = cur ? cur + ' ' + tag : tag;
  autoResize(input);
  _updateSendBtnState();
  closeTransferDialog();
  input.focus();
}

// ── 钱包面板 ──
async function openWalletPanel() {
  $('walletPanelOverlay').classList.add('show');
  closeSidebar();
  try {
    const [balRes, txRes] = await Promise.all([
      api('GET', '/api/wallet/balance'),
      api('GET', '/api/wallet/transactions?limit=50')
    ]);
    $('walletBalanceValue').textContent = `¥${(balRes.balance || 0).toFixed(2)}`;
    const list = $('walletTxList');
    if (!txRes || txRes.length === 0) {
      list.innerHTML = '<div class="wallet-tx-empty">暂无转账记录</div>';
    } else {
      list.innerHTML = txRes.map(tx => {
        const isAi = tx.record_type === 'wallet_ai';
        const d = new Date(tx.created_at * 1000);
        const timeStr = `${d.getMonth()+1}/${d.getDate()} ${String(d.getHours()).padStart(2,'0')}:${String(d.getMinutes()).padStart(2,'0')}`;
        const sign = tx.amount >= 0 ? '+' : '';
        const cls = tx.amount >= 0 ? 'positive' : 'negative';
        const aName = (worldBook && worldBook.ai_name) || 'AI';
        const uName = (worldBook && worldBook.user_name) || '用户';
        let desc = tx.description || (isAi ? `${aName}转账` : `${uName}转账`);
        desc = desc.replace(/AI转账给用户/g, `${aName}转账给${uName}`).replace(/用户转账/g, `${uName}转账`);
        return `<div class="wallet-tx-item"><div><div class="wallet-tx-desc">${escHtml(desc)}</div><div class="wallet-tx-time">${timeStr}</div></div><div class="wallet-tx-amount ${cls}">${sign}${tx.amount.toFixed(2)}</div></div>`;
      }).join('');
    }
  } catch(e) {
    $('walletTxList').innerHTML = '<div class="wallet-tx-empty">加载失败</div>';
  }
}
function closeWalletPanel() {
  $('walletPanelOverlay').classList.remove('show');
}

// All page/frame state above must exist before opening the initial desktop.
window.AionRps?.bind({
  container: $('messages'),
  composer: $('rpsComposer'),
  onPendingChange: () => _updateSendBtnState(),
  getContext: () => ({ scope: 'private', source_id: currentConvId,
    visible: !$('subPageOverlay')?.classList.contains('show'),
    names: { user: worldBook.user_name || '你', aion: worldBook.ai_name || 'AI' }, actors: ['aion'] }),
  getOptions: () => ({ context_limit: parseInt($('contextSlider').value) || 30,
    tts_enabled: ttsEnabled, tts_voice: ttsVoiceId, whisper_mode: whisperMode }),
  onError: message => (typeof aionAlert === 'function' ? aionAlert : alert)(message),
});
window.AionCellarBar?.bind({
  host: $('cellarBarHost'),
  getContext: () => ({ space_type: 'private_chat', space_id: currentConvId }),
  onNotify: message => (typeof showToast === 'function' ? showToast(message) : (typeof aionAlert === 'function' ? aionAlert(message) : null)),
});
window.AionPat?.bind({
  container: $('messages'),
  getContext: () => ({
    scope: 'private', source_id: currentConvId,
    names: { user: worldBook.user_name || '你', aion: worldBook.ai_name || 'AI' },
  }),
  onSent: message => handleSync({ type: 'msg_created', data: message }),
});
function ensurePrivateTocMounted() {
  if (typeof document === 'undefined' || typeof window === 'undefined' || !window.WindowTocUI?.mount || window.WindowTocUI.instance) return;
  const stackEl = document.getElementById('privateSidebarStack');
  if (!stackEl) return;
  window.WindowTocUI.mount({
    scopeType: 'private',
    stackEl,
    listPaneEl: document.getElementById('privateListPane'),
    tocPaneEl: document.getElementById('privateTocPane'),
    tocBodyEl: document.getElementById('privateTocBody'),
    listCountEl: document.getElementById('privateListCount'),
    tocCountEl: document.getElementById('privateTocCount'),
    getScopeId: () => currentConvId || '',
    getContextLimit: () => parseInt(document.getElementById('contextSlider')?.value || localStorage.getItem('aion_context_limit') || '30', 10) || 30,
    onJump: async (msgId, _chapter, originScopeId) => {
      const targetConvId = originScopeId || currentConvId;
      if (targetConvId && currentConvId === targetConvId) {
        await jumpToChatMessage(targetConvId, msgId);
      }
    },
    closeMobileSidebar: () => {
      if (typeof sidebarMobile !== 'undefined' && sidebarMobile?.matches) closeSidebar();
    },
  });
}
ensurePrivateTocMounted();
const privateMessageReadCheck = window.AionMessageNotifications?.watchConversation('chat', $('messages'), () => {
  if ($('subPageOverlay')?.classList.contains('show')) return null;
  if (typeof privateHistoryPager !== 'undefined' && (privateHistoryPager?.jumping || privateHistoryPager?.hasNewer)) return null;
  return { id: currentConvId, messages: currentMessages.filter(message => message.conv_id === currentConvId) };
});
window.AionMessageNotifications?.watchScopes?.(() => {
  if (Array.isArray(conversations) && conversations.length) renderConvList();
});
startChatApp();

let expressiveReplaySequence = 0;
window.ExpressiveVoice?.configure((url, text) => {
  const id = "ev_" + Date.now() + "_" + (++expressiveReplaySequence);
  const now = Date.now() / 1000;
  enqueueTTSChunk(id, 0, url, now, _clientId, text, true);
  finishTTSForMsg(id, now, _clientId);
}, { audio: ttsAudio, isPlaying: () => ttsPlaying, stop: stopLiveTTSQueue, scope: 'private' });
