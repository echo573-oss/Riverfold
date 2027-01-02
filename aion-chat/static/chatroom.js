/* ── Aion 聊天室前端逻辑 ── */

const API = '/api/chatroom';
const CHATROOM_THEME_KEY = 'aion_chat_theme';
let currentRoom = null;
let crPeerDmSelected = false;
let rooms = [];
let isSending = false;
let isAiChatting = false;
let chatroomModel = '';
let chatroomConnorModel = 'Codex';
let chatroomDefaultModel = '';
let chatroomDefaultConnorModel = '';
let chatroomReplyOrder = 'random';
let isReplyOnce = false;
let chatroomModels = [];
let crStartupModelsReady = false;

function crRequireModels() {
  if (crStartupModelsReady) return true;
  toast('正在加载模型设置，请稍后发送');
  return false;
}
let pendingAttachments = [];  // [{url, type, name}]
let crMessagesById = {};
let memSourceMemId = null;
let memSourceMessages = [];
let chatroomMemoryCache = [];
let chatroomMemoryKindFilter = 'all';
let chatroomMemoryKindMenuId = null;
let crMsgDebugData = {};
let crSystemLogs = [];
let crLogLoadVersion = 0;
let crSysLogHasUnreadError = false;
const CR_AMBIENT_LOCAL_ARMED_KEY = 'aion_chatroom_ambient_local_armed';
const CR_TTS_VOICES_CACHE_KEY = 'chatroom_tts_voices_v1';
const CR_SETTINGS_SNAPSHOT_PREFIX = 'chatroom_settings_snapshot_v2_';
const CR_SYNC_SEQ_KEY = 'aion_sync_seq_v1:chatroom';
let crSettingsDirtyAt = 0;
const crPendingResidentDigests = new Set();
let crSettingsLoadingRoomId = null;
let crSyncReplayPromise = null;
let crSyncReplayAgain = false;
// 最近一次读到的最新一页消息 ID：补读时据此判断哪些正在看的消息不在这一页里、需要单独重读。
let crLatestPageIds = new Set();
let crRoomMessageLoad = null;
let crRoomMessageGeneration = 0;
let crRenderedRoomId = null;
let crMessageRevision = 0;
window.isAionClientUpdateBusy = () => isSending || isAiChatting || isReplyOnce
  || !!_ttsEngine?.playing || !!document.querySelector('.rps-dialog[open]')
  || (!!document.getElementById('settingsOverlay')?.classList.contains('active') && !!crSettingsDirtyAt);

window.addEventListener('aion-client-update-ready', () => {
  if (window.__aionClientUpdateScheduled) return;
  window.__aionClientUpdateScheduled = true;
  const reloadWhenIdle = () => {
    const active = document.activeElement;
    const editing = active && active.matches?.('input,textarea,select,[contenteditable="true"]');
    const settingsDirty = document.getElementById('settingsOverlay')?.classList.contains('active')
      && !!crSettingsDirtyAt;
    if (isSending || isAiChatting || editing || settingsDirty || _ttsEngine?.playing) {
      setTimeout(reloadWhenIdle, 1500);
      return;
    }
    location.reload();
  };
  setTimeout(reloadWhenIdle, 800);
});

document.addEventListener('click', () => {
  if (!chatroomMemoryKindMenuId) return;
  chatroomMemoryKindMenuId = null;
  renderChatroomMemories();
});

function crMakeAmbientClientId() {
  try {
    if (crypto?.randomUUID) return `ambient_${crypto.randomUUID()}`;
  } catch(e) {}
  return `ambient_${Date.now()}_${Math.random().toString(36).slice(2, 10)}`;
}
const crAmbientClientId = crMakeAmbientClientId();
let crAmbientVoiceEnabled = false;
let crAmbientLocalArmed = localStorage.getItem(CR_AMBIENT_LOCAL_ARMED_KEY) === '1';
let crAmbientOwned = false;
let crAmbientOwner = null;
let crAmbientClaimInFlight = false;
let crAmbientHeartbeatTimer = null;
let crAmbientWakeWord = '现在立刻唤醒';
let crAmbientStopWord = '结束立刻唤醒';
let crAmbientMinChars = 500;
let crAmbientIntervalSec = 120;
let crAmbientCooldownSec = 180;
let crAmbientStream = null;
let crAmbientAudioCtx = null;
let crAmbientAnalyser = null;
let crAmbientUseNative = false;
let crAmbientNativeChunks = [];
let crAmbientNativeRecording = false;
let crAmbientNativeSegmentChunks = [];
let crAmbientVadTimer = null;
let crAmbientMediaRecorder = null;
let crAmbientChunks = [];
let crAmbientRecording = false;
let crAmbientSegmentStartedAt = 0;
let crAmbientSilenceStartedAt = 0;
let crAmbientSpeechFrames = 0;
let crAmbientNoiseFloor = 0.008;
let crAmbientTranscriptBuffer = [];
let crAmbientBufferExpanded = false;
let crAmbientLastCheckAt = 0;
let crAmbientWakePendingUntil = 0;
let crAmbientEvaluating = false;
let crAmbientDiscardSegment = false;
let crAmbientPausedForTts = false;
let crAmbientTtsResumeTimer = null;
let crAmbientLastUserToggleAt = 0;
let crAmbientResumeRetryTimer = null;

function applyChatroomTheme(theme) {
  const next = theme === 'light' ? 'light' : 'dark';
  document.documentElement.dataset.theme = next;
  document.body.dataset.theme = next;
  document.documentElement.style.backgroundColor = next === 'dark' ? '#03061c' : '#f5e5e4';
  localStorage.setItem(CHATROOM_THEME_KEY, next);
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute('content', next === 'dark' ? '#050923' : '#f5e5e4');
  if (window.AionStatusBar) window.AionStatusBar.setBarStyle(next);
}

window.applyChatroomTheme = applyChatroomTheme;
applyChatroomTheme(localStorage.getItem(CHATROOM_THEME_KEY) || 'dark');

window.addEventListener('storage', (e) => {
  if (e.key === CHATROOM_THEME_KEY) applyChatroomTheme(e.newValue || 'dark');
});

// ── 密语模式 ──
let crWhisperMode = false;
const crHandledToyEvents = new Set();

const AVATARS = {
  user: '/public/UserIcon.png',
  aion: '/public/gropicon1.png',
  connor: '/public/codexicon.png',
};

function getChatroomAvatar(sender) {
  if (crIsResident(sender)) return crSenderAvatar(sender);
  const fallback = AVATARS[sender] || AVATARS.user;
  const roleKey = sender === 'aion' ? 'aion_group' : (sender === 'connor' ? 'connor' : 'user');
  return window.AionSkin ? window.AionSkin.getAvatar(roleKey, fallback) : fallback;
}

window.addEventListener('aion-skin-changed', () => {
  document.querySelectorAll('.avatar[data-pat-target]').forEach(img => {
    const sender = img.getAttribute('data-pat-target');
    if (sender) img.src = getChatroomAvatar(sender);
  });
});

let crUserName = '我';
let crAiName = 'AI';
let crConnorName = '第二AI';
// 新居民的显示名：来自房间成员投影与可单聊居民列表（服务端按居民登记给出），不按 ID 显示。
const crResidentNames = {};

// 给分文件的群聊模块（group-chat-upgrade.js）读当前房间、模型列表与同步成员/线路变更；currentRoom/chatroomModels 是脚本级 let 变量，不在 window 上。
function crGetCurrentRoom() { return currentRoom; }
function crGetChatroomModels() { return chatroomModels; }
let crRoomSyncSeq = 0;
const crRoomMutationSeq = Object.create(null);
function crGetRoomMutationSeq(roomId) { return roomId ? (crRoomMutationSeq[roomId] || 0) : 0; }
function crRoomMemberVersion(room) {
  const raw = room?.member_version ?? room?.version;
  if (raw === undefined || raw === null || raw === '') return null;
  const num = Number(raw);
  return Number.isFinite(num) ? num : null;
}
function crIsStaleRoomState(existingRoom, incomingData) {
  const prevVer = crRoomMemberVersion(existingRoom);
  const nextVer = crRoomMemberVersion(incomingData);
  if (prevVer !== null && nextVer !== null && nextVer < prevVer) return true;
  const previous = existingRoom?.resident_direct;
  const next = incomingData?.resident_direct;
  return !!(previous && next && previous.id === next.id && next.updated_at < previous.updated_at);
}
function crMergeCachedSettingsRoom(cachedRoom, liveRoom) {
  if (!cachedRoom) return liveRoom;
  if (!liveRoom) return cachedRoom;
  const staleCache = crIsStaleRoomState(liveRoom, cachedRoom);
  const merged = { ...cachedRoom };
  if (staleCache) {
    // 旧缓存的成员版本落后于内存权威状态：剥离旧权限、成员与线路投影，绝不覆盖较新房间状态。
    for (const key of ['legacy_scene', 'current_speakers', 'resident_effort_routes', 'resident_direct', 'members', 'aion_model', 'connor_model', 'member_version', 'version']) {
      delete merged[key];
    }
  }
  for (const [k, v] of Object.entries(liveRoom)) {
    if (v !== undefined) merged[k] = v;
  }
  if (!staleCache
      && typeof liveRoom.legacy_scene === 'boolean'
      && typeof cachedRoom.legacy_scene === 'boolean'
      && cachedRoom.legacy_scene !== liveRoom.legacy_scene) {
    if (liveRoom.current_speakers === undefined) delete merged.current_speakers;
    if (liveRoom.resident_effort_routes === undefined) delete merged.resident_effort_routes;
  }
  return merged;
}
function crMergeFetchedRooms(fetched, startedSeqs = {}) {
  const prevById = new Map((rooms || []).map(r => [r.id, r]));
  return (fetched || []).map(room => {
    const prev = prevById.get(room.id);
    const mutated = crGetRoomMutationSeq(room.id) !== (startedSeqs[room.id] || 0);
    if (prev && (mutated || crIsStaleRoomState(prev, room))) {
      const prevVer = crRoomMemberVersion(prev);
      return {
        ...room,
        ...(prevVer !== null ? { member_version: prevVer } : {}),
        ...(typeof prev.legacy_scene === 'boolean' ? { legacy_scene: prev.legacy_scene } : {}),
        ...(Array.isArray(prev.current_speakers) ? { current_speakers: prev.current_speakers } : {}),
        ...(Array.isArray(prev.resident_effort_routes) ? { resident_effort_routes: prev.resident_effort_routes } : {}),
        ...(prev.resident_direct !== undefined ? { resident_direct: prev.resident_direct } : {}),
        ...(typeof prev.aion_model === 'string' ? { aion_model: prev.aion_model } : {}),
        ...(typeof prev.connor_model === 'string' ? { connor_model: prev.connor_model } : {}),
      };
    }
    return room;
  });
}
function crSyncRoomMembersState(roomId, data, options = {}) {
  if (!roomId || !data) return false;
  const existing = (currentRoom?.id === roomId ? currentRoom : null)
    || (Array.isArray(rooms) ? rooms.find(r => r.id === roomId) : null);
  // 任何来源（含本地 markMutation 与远端 WS）都不得用较低 member_version 回滚已前进的权威状态。
  if (crIsStaleRoomState(existing, data)) {
    return false;
  }
  if (options.expectedMutationSeq !== undefined
      && crGetRoomMutationSeq(roomId) !== options.expectedMutationSeq) {
    return false;
  }
  if (options.markMutation) {
    crRoomMutationSeq[roomId] = ++crRoomSyncSeq;
  }
  const patch = {};
  const ver = crRoomMemberVersion(data);
  if (ver !== null) patch.member_version = ver;
  if (typeof data.legacy_scene === 'boolean') patch.legacy_scene = data.legacy_scene;
  if (Array.isArray(data.current_speakers)) patch.current_speakers = data.current_speakers;
  // 私聊线路与档位必须成对同步；旧设置事件可能没有带线路快照。
  if (Array.isArray(data.resident_effort_routes)
      && (!existing?.resident_direct || data.resident_direct !== undefined)) {
    patch.resident_effort_routes = data.resident_effort_routes;
  }
  if (data.resident_direct !== undefined) patch.resident_direct = data.resident_direct;
  if (data.group_options) patch.group_options = data.group_options;
  if (typeof data.aion_model === 'string') patch.aion_model = data.aion_model;
  if (typeof data.connor_model === 'string') patch.connor_model = data.connor_model;
  if (options.fullRoom) {
    if (data.title != null) patch.title = data.title;
    if (Array.isArray(data.members)) patch.members = data.members;
    if (typeof data.include_cross_messages === 'boolean') patch.include_cross_messages = data.include_cross_messages;
    if (typeof data.include_peer_dm === 'boolean') patch.include_peer_dm = data.include_peer_dm;
    if (typeof data.context_limit === 'number') patch.context_limit = data.context_limit;
    if (typeof data.context_minutes === 'number') patch.context_minutes = data.context_minutes;
    if (typeof data.ai_chat_rounds === 'number') patch.ai_chat_rounds = data.ai_chat_rounds;
    if (typeof data.steward === 'boolean') patch.steward = data.steward;
    if (typeof data.steward_sentinel_route === 'string') patch.steward_sentinel_route = data.steward_sentinel_route;
    if (data.reasoning_effort !== undefined) patch.reasoning_effort = data.reasoning_effort;
    if (data.ai302_effort !== undefined) patch.ai302_effort = data.ai302_effort;
  }
  if (Array.isArray(rooms)) {
    rooms = rooms.map(r => r.id === roomId ? { ...r, ...patch } : r);
  }
  // 即使更新针对非当前窗口，也同步刷新其设置缓存，避免切回打开设置时旧缓存倒灌。
  if (options.updateSnapshot !== false
      && typeof crLoadSettingsSnapshot === 'function'
      && typeof crSaveSettingsSnapshot === 'function') {
    const cached = crLoadSettingsSnapshot(roomId);
    if (cached?.room && !crIsStaleRoomState(cached.room, patch)) {
      crSaveSettingsSnapshot({ ...cached.room, ...patch }, cached.config || crCurrentSettingsConfig());
    }
  }
  if (currentRoom?.id !== roomId) return true;
  const prevFullAccess = typeof crRoomAccess !== 'function' || crRoomAccess(currentRoom) === 'full';
  currentRoom = { ...currentRoom, ...patch };
  if (patch.title != null && typeof roomTitleEl !== 'undefined' && roomTitleEl) {
    roomTitleEl.textContent = currentRoom.title;
  }
  const isFullAccess = typeof crRoomAccess !== 'function' || crRoomAccess(currentRoom) === 'full';
  const canSyncSelects = !!options.syncModelSelects || !crSettingsDirtyAt;
  const settingsOpen = typeof document !== 'undefined'
    && !!document.getElementById('settingsOverlay')?.classList.contains('active');
  if (isFullAccess && canSyncSelects) {
    if (typeof data.aion_model === 'string') {
      chatroomModel = data.aion_model || chatroomDefaultModel || chatroomModel;
      const aionSel = typeof document !== 'undefined' ? document.getElementById('setAionModel') : null;
      if (aionSel) aionSel.innerHTML = renderModelOptions(chatroomModel);
    }
    if (typeof data.connor_model === 'string') {
      chatroomConnorModel = data.connor_model || chatroomDefaultConnorModel || chatroomConnorModel;
      const connorSel = typeof document !== 'undefined' ? document.getElementById('setConnorModel') : null;
      if (connorSel) connorSel.innerHTML = renderModelOptions(chatroomConnorModel);
    }
  }
  if (typeof crApplyRoomAccess === 'function') crApplyRoomAccess();
  if (typeof updateHeaderActions === 'function') updateHeaderActions();
  if (settingsOpen) {
    const replyOrderField = document.getElementById('fieldReplyOrder');
    if (replyOrderField) {
      replyOrderField.style.display = (currentRoom.type === 'connor_1v1' || !isFullAccess) ? 'none' : '';
    }
    if (options.refreshEffort !== false && typeof crModelEffort === 'function') {
      crModelEffort(false, currentRoom);
    }
  } else if (options.refreshEffort !== false && options.syncModelSelects && typeof crModelEffort === 'function') {
    crModelEffort(false, currentRoom);
  }
  // 传统群聊扩员为非 legacy_scene 时立即停止并释放环境侦听，避免继续采集或提交环境音频。
  if (typeof crAmbientSyncRunning === 'function') {
    const ambientRunning = !isFullAccess && (
      (typeof crAmbientIsCapturing === 'function' && crAmbientIsCapturing())
      || (typeof crAmbientOwned !== 'undefined' && crAmbientOwned)
    );
    if (prevFullAccess !== isFullAccess || ambientRunning) {
      crAmbientSyncRunning().catch(() => {});
    }
  }
  return true;
}

function crIsAnonymousSender(sender) {
  return typeof sender === 'string' && sender.startsWith('anon:');
}

function crAnonymousAvatar(alias) {
  if (typeof window !== 'undefined' && window.GroupChatUpgrade?.anonymousAvatarDataUrl) {
    return window.GroupChatUpgrade.anonymousAvatarDataUrl(alias);
  }
  return crResidentInitialAvatar(alias || '匿名');
}

function crName(sender) {
  if (crIsAnonymousSender(sender)) return sender.slice(5) || '匿名成员';
  return { user: crUserName || '我', aion: crAiName || 'AI', connor: crConnorName || '第二AI' }[sender]
    || crResidentNames[sender] || (crIsResident(sender) ? '居民' : sender);
}

function crRememberResidentNames(members) {
  for (const member of members || []) {
    if (member && crIsResident(member.id) && member.name) crResidentNames[member.id] = member.name;
  }
}

window.AionRps?.bind({
  container: document.getElementById('messages'),
  composer: document.getElementById('rpsComposer'),
  getContext: () => ({ scope: 'chatroom', source_id: currentRoom?.id,
    names: { user: crName('user'), aion: crName('aion'), connor: crName('connor') },
    actors: currentRoom?.type === 'connor_1v1'
      ? [crDirectPartner()].filter(id => !crIsResident(id)) : ['aion', 'connor'] }),
  getOptions: () => ({ model: chatroomModel, connor_model: chatroomConnorModel,
    tts_enabled: crTtsEnabled, tts_aion_voice: crTtsAionVoice,
    tts_connor_voice: crTtsConnorVoice, whisper_mode: crWhisperMode }),
  onError: message => toast(message),
});
window.AionCellarBar?.bind({
  host: document.getElementById('cellarBarHost'),
  getContext: () => ({
    space_type: currentRoom?.type === 'connor_1v1' ? 'chatroom_direct' : 'chatroom_group',
    space_id: currentRoom?.id || '',
  }),
  onNotify: message => toast(message),
});
window.AionPat?.bind({
  container: document.getElementById('messages'),
  getContext: () => ({
    scope: 'chatroom', source_id: currentRoom?.id,
    names: { user: crName('user'), aion: crName('aion'), connor: crName('connor') },
  }),
  onSent: message => {
    if (message.room_id !== currentRoom?.id) return;
    if (!messagesEl.querySelector(`[data-msg-id="${message.id}"]`)) appendMessage(message);
  },
});

function applyChatroomNames(cfg = {}) {
  crAiName = cfg.ai_name || crAiName || 'AI';
  crUserName = cfg.user_name || crUserName || '我';
  crConnorName = cfg.connor_name || crConnorName || '第二AI';

  const aionVoice = document.getElementById('setTtsAionVoice');
  if (aionVoice?.previousElementSibling) aionVoice.previousElementSibling.textContent = `${crAiName} 音色`;
  const connorVoice = document.getElementById('setTtsConnorVoice');
  if (connorVoice?.previousElementSibling) connorVoice.previousElementSibling.textContent = `${crConnorName} 音色`;
  const walletTitle = document.querySelector('.wallet-panel-header span');
  if (walletTitle) walletTitle.textContent = `💰 ${crConnorName} 的钱包`;
  const optAion = document.getElementById('optAion');
  if (optAion) optAion.textContent = `${crAiName} 优先`;
  const optConnor = document.getElementById('optConnor');
  if (optConnor) optConnor.textContent = `${crConnorName} 优先`;
  const replyAionBtn = document.getElementById('replyAionBtn');
  if (replyAionBtn) replyAionBtn.textContent = `${crAiName} 说`;
  const replyConnorBtn = document.getElementById('replyConnorBtn');
  if (replyConnorBtn) replyConnorBtn.textContent = `${crConnorName} 说`;
  const aionModelLabel = document.querySelector('#fieldAionModel label');
  if (aionModelLabel) aionModelLabel.textContent = `${crAiName} 模型线路`;
  const connorModelLabel = document.querySelector('#fieldConnorModel label');
  if (connorModelLabel) connorModelLabel.textContent = `${crConnorName} 模型线路`;
  updateHeaderActions();
}

// ── 音效 ──
const sndSend = new Audio('/public/发送消息.mp3');
function playSend() { sndSend.currentTime = 0; sndSend.play().catch(() => {}); }

// ── TTS 语音合成（统一从服务端加载配置，init 时拉取）──
let crTtsEnabled = false;
let crTtsAionVoice = '';
let crTtsConnorVoice = '';
const crSeenTTSChunks = new Set();
const crSeenTTSDone = new Set();
const crTtsMsgSenders = {};
let crWs = null;
let crTtsAcceptAfter = Date.now() / 1000;
let crTtsPlaybackActiveAt = Date.now() / 1000;
const crSuppressedTTSMsgIds = new Set();
const crIsEmbedded = (() => {
  try { return window.parent && window.parent !== window; }
  catch(e) { return false; }
})();

function crGetParentAudio(key) {
  if (!crIsEmbedded) return null;
  try {
    const parentWin = window.parent;
    if (!parentWin || parentWin === window || !parentWin.document?.body) return null;
    const storeKey = `_cr_${key}Audio`;
    if (!parentWin[storeKey]) {
      const audio = parentWin.document.createElement('audio');
      audio.style.display = 'none';
      parentWin.document.body.appendChild(audio);
      parentWin[storeKey] = audio;
    }
    return parentWin[storeKey];
  } catch(e) {
    return null;
  }
}

function crCreateHiddenAudio() {
  if (window.createAionTtsAudio) return window.createAionTtsAudio();
  try {
    const audio = document.createElement('audio');
    audio.preload = 'auto';
    audio.setAttribute('playsinline', '');
    audio.style.display = 'none';
    document.body.appendChild(audio);
    return audio;
  } catch(e) {
    return new Audio();
  }
}

function crReportAudioPlayFailure(label, err, audio) {
  const mediaErr = audio?.error;
  const detail = {
    name: err?.name || '',
    message: err?.message || '',
    mediaCode: mediaErr?.code || 0,
    mediaMessage: mediaErr?.message || '',
    networkState: audio?.networkState,
    readyState: audio?.readyState,
    src: audio?.currentSrc || audio?.src || '',
  };
  console.warn(`[chatroom TTS] ${label} play failed`, detail);
  const reason = detail.name || detail.mediaMessage || '浏览器没有开始播放';
  try { toast(`语音播放失败：${reason}`); } catch(e) {}
}

function crRememberTTSMsgSender(msgId, sender) {
  if (msgId && sender) crTtsMsgSenders[msgId] = sender;
}

function crSenderForTTSMsg(msgId) {
  if (crTtsMsgSenders[msgId]) return crTtsMsgSenders[msgId];
  const stored = crMessagesById[msgId]?.sender;
  if (stored) return stored;
  if (String(msgId || "").endsWith("_a")) return "aion";
  if (String(msgId || "").endsWith("_c")) return "connor";
  return crDirectPartner() || "aion";
}

function crNotifyVoiceCallTTSStart(msgId, seq, item) {
  if (!window.VoiceCall || !window.VoiceCall.handleTTSChunkStart) return;
  const sender = crSenderForTTSMsg(msgId);
  window.VoiceCall.handleTTSChunkStart({
    surface: "chatroom",
    msgId,
    seq,
    url: item?.url || item,
    text: item?.text || "",
    sender,
    speakerName: crName(sender)
  });
}

function crNotifyVoiceCallTTSChunkEnd(msgId) {
  if (window.VoiceCall && window.VoiceCall.handleTTSChunkEnd) {
    window.VoiceCall.handleTTSChunkEnd({ surface: "chatroom", msgId });
  }
}

function crNotifyVoiceCallTTSEnd() {
  if (window.VoiceCall && window.VoiceCall.handleTTSEnd) {
    window.VoiceCall.handleTTSEnd({ surface: "chatroom" });
  }
}

// TTS 播放引擎：Audio 使用本地对象（可靠播放），离开页面时移交给 parent（尽力续播）
const _ttsEngine = (function() {
  // 在 parent 上预建一个 handoff audio，用于离开页面后续播当前片段
  const _handoffAudio = crGetParentAudio('ttsHandoff');

  const audio = crCreateHiddenAudio();
  let _cbId = 0; // 回调去重 ID，防止 onended/onerror/catch 多次触发
  let _resumeTimer = null;
  let _stopRequested = false;

  const clearResumeTimer = () => {
    if (_resumeTimer) {
      clearTimeout(_resumeTimer);
      _resumeTimer = null;
    }
  };

  const scheduleResume = () => {
    if (_stopRequested || !eng.playing || !eng.audio.src || eng.audio.ended || !eng.audio.paused) return;
    if (_resumeTimer) return;
    _resumeTimer = setTimeout(() => {
      _resumeTimer = null;
      if (_stopRequested || !eng.playing || !eng.audio.src || eng.audio.ended || !eng.audio.paused) return;
      eng.audio.play().catch(() => {
        scheduleResume();
      });
    }, 1500);
  };

  const eng = {
    audio: audio,
    playing: false,
    chunkQueues: {},
    playOrder: [],
    _next() {
      eng.audio.prefetchQueued?.(eng.chunkQueues, eng.playOrder);
      while (eng.playOrder.length > 0) {
        const msgId = eng.playOrder[0];
        const q = eng.chunkQueues[msgId];
        if (!q) { eng.playOrder.shift(); continue; }
        let item = q.chunks[q.nextPlay];
        let url = item && typeof item === "object" ? item.url : item;
        if (url === undefined) {
          if (q.finished) {
            const maxSeq = Object.keys(q.chunks).length > 0 ? Math.max(...Object.keys(q.chunks).map(Number)) : -1;
            if (q.nextPlay > maxSeq) { eng.audio.endSpeech?.(); eng.playOrder.shift(); delete eng.chunkQueues[msgId]; continue; }
            while (q.nextPlay <= maxSeq && q.chunks[q.nextPlay] === undefined) q.nextPlay++;
            if (q.nextPlay > maxSeq) { eng.audio.endSpeech?.(); eng.playOrder.shift(); delete eng.chunkQueues[msgId]; continue; }
            item = q.chunks[q.nextPlay];
            url = item && typeof item === "object" ? item.url : item;
          }
          if (url === undefined) {
            eng.playing = false;
            crAmbientResumeAfterTts();
            return;
          }
        }
        eng.playing = true;
	        _stopRequested = false;
	        clearResumeTimer();
	        crAmbientPauseForTts();
	        const myId = ++_cbId;
	        const seq = q.nextPlay;
	        let startNotified = false;
	        const notifyStart = () => {
	          if (startNotified) return;
	          startNotified = true;
	          crNotifyVoiceCallTTSStart(msgId, seq, item);
	        };
	        const advance = () => {
	          if (myId !== _cbId) return; // 过时回调，忽略
	          clearResumeTimer();
	          _cbId++;
	          eng.playing = false;
	          q.nextPlay++;
	          crNotifyVoiceCallTTSChunkEnd(msgId);
	          eng._next();
	        };
	        const localOnly = /^\/api\/tts\/audio\/[A-Za-z0-9_-]+_expressive$/.test(url)
	          && !!window.AionOfflineChat?.isOffline?.()
	          && typeof eng.audio.playLocal === 'function';
	        eng.audio.beginSpeech?.();
	        eng.audio.src = url;
	        eng.audio.onended = () => {
	          if (myId !== _cbId) return;
	          (q.offlinePlayed ||= new Set()).add(seq);
	          window.AionTtsReplayPlaylist?.rememberFinished?.(msgId, q);
	          window.VoiceCall?.reportTTSPlayed?.(msgId, seq, { ws: typeof crWs !== 'undefined' ? crWs : null });
	          advance();
	        };
	        eng.audio.onerror = () => {
	          if (localOnly) toast('这条语音没有缓存在手机上');
	          advance();
	        };
	        eng.audio.onplaying = () => {
	          clearResumeTimer();
	          notifyStart();
	        };
        eng.audio.onpause = () => {
          if (myId !== _cbId || eng.audio.ended) return;
          scheduleResume();
        };
	        (localOnly ? eng.audio.playLocal() : eng.audio.play()).then(notifyStart).catch((err) => {
          if (localOnly) {
            toast('这条语音没有缓存在手机上');
            advance();
            return;
          }
          // 外部 App 抢占音频焦点时，play() 可能会短暂失败；保留当前分片，等待焦点恢复。
          crReportAudioPlayFailure('live chunk', err, eng.audio);
          scheduleResume();
        });
        return;
	      }
	      eng.audio.endSpeech?.();
	      eng.playing = false;
	      crAmbientResumeAfterTts();
	      crNotifyVoiceCallTTSEnd();
	    },
	    enqueue(msgId, seq, url, text = "") {
	      if (!eng.chunkQueues[msgId]) {
	        eng.chunkQueues[msgId] = { nextPlay: 0, chunks: {}, finished: false };
	        eng.playOrder.push(msgId);
	      }
	      eng.chunkQueues[msgId].chunks[seq] = { url, text: text || "" };
	      eng.audio.prefetchQueued?.(eng.chunkQueues, eng.playOrder);
	      if (!eng.playing) eng._next();
	    },
    finish(msgId) {
      const q = eng.chunkQueues[msgId];
      if (!q) return;
      window.AionTtsReplayPlaylist?.remember(msgId, Object.keys(q.chunks).map(Number).sort((a, b) => a - b)
        .map(seq => typeof q.chunks[seq] === 'object' ? q.chunks[seq].url : q.chunks[seq]));
      q.offlineDone = true;
      window.AionTtsReplayPlaylist?.rememberFinished?.(msgId, q);
      q.finished = true;
      while (eng.playOrder.length > 0) {
        const id = eng.playOrder[0];
        const qq = eng.chunkQueues[id];
        if (!qq || !qq.finished) break;
        const maxSeq = Object.keys(qq.chunks).length > 0 ? Math.max(...Object.keys(qq.chunks).map(Number)) : -1;
        if (qq.nextPlay > maxSeq) { eng.audio.endSpeech?.(); eng.playOrder.shift(); delete eng.chunkQueues[id]; } else break;
      }
      if (!eng.playing) eng._next();
    },
    connectionLost() {
      for (const queue of Object.values(eng.chunkQueues)) queue.finished = true;
      if (!eng.playing) eng._next();
    },
    stop() {
      _cbId++;
      _stopRequested = true;
      clearResumeTimer();
	      eng.audio.pause(); eng.audio.src = '';
	      eng.audio.endSpeech?.();
	      eng.chunkQueues = {}; eng.playOrder = []; eng.playing = false;
	      crAmbientResumeAfterTts(500);
	      crNotifyVoiceCallTTSEnd();
	    }
  };

  // 页面卸载时，把当前正在播放的音频移交到 parent audio 续播
  if (_handoffAudio && !crIsEmbedded) {
    window.addEventListener('pagehide', () => {
      if (eng.playing && eng.audio.src && !eng.audio.paused) {
        try {
          _handoffAudio.src = eng.audio.src;
          _handoffAudio.currentTime = eng.audio.currentTime;
          _handoffAudio.play().catch(() => {});
        } catch(e) {}
      }
    });
  }

  return eng;
})();
let crTtsAudio = _ttsEngine.audio;

function crTtsPlaybackAllowed() {
  return window.AionTtsAudio?.isForeground?.() !== false;
}

window.onAionAppForegroundChanged = () => crSendTTSState();

function crCurrentTTSVoice() {
  return crTtsAionVoice || crTtsConnorVoice || '';
}

function crSendTTSState() {
  window.AionTtsAudio?.setAutoPlaybackState?.(crTtsEnabled, crCurrentTTSVoice(), crTtsPlaybackActiveAt);
  if (!crWs || crWs.readyState !== WebSocket.OPEN) return;
  crWs.send(JSON.stringify({
    type: 'tts_state',
    enabled: crTtsEnabled,
    voice: crCurrentTTSVoice(),
    can_play: crTtsPlaybackAllowed(),
    active_at: crTtsPlaybackActiveAt,
    client_id: crAmbientClientId
  }));
}

function crRefreshTTSPlaybackState() {
  crSendTTSState();
}

let crTtsPlaybackStateLastSent = 0;
function crBumpTTSPlaybackState() {
  const now = Date.now();
  if (now - crTtsPlaybackStateLastSent < 1000) return;
  crTtsPlaybackStateLastSent = now;
  crTtsPlaybackActiveAt = now / 1000;
  crSendTTSState();
}

function crCancelTTSMessage(msgId) {
  if (!msgId) return;
  crSuppressTTSMsg(msgId);
  const index = _ttsEngine.playOrder.indexOf(msgId);
  if (index === 0) crStopTTS();
  else if (index > 0) {
    delete _ttsEngine.chunkQueues[msgId];
    _ttsEngine.playOrder.splice(index, 1);
  }
}

function crSuppressTTSMsg(msgId) {
  if (msgId) crSuppressedTTSMsgIds.add(msgId);
}

function crShouldAcceptTTSMsg(msgId, createdAt, targetClientId) {
  if (!msgId || crSuppressedTTSMsgIds.has(msgId)) return false;
  if ((crMessagesById[msgId]?.attachments || []).some(att => att.type === 'chatroom_reply_failure')) return false;
  if (targetClientId && targetClientId !== crAmbientClientId) return false;
  const ts = Number(createdAt || 0);
  if (ts && ts < crTtsAcceptAfter) {
    crSuppressTTSMsg(msgId);
    return false;
  }
  return true;
}

document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'hidden') crRefreshTTSPlaybackState();
  else crBumpTTSPlaybackState();
});
window.addEventListener('pagehide', crRefreshTTSPlaybackState);
window.addEventListener('pageshow', crBumpTTSPlaybackState);
document.addEventListener('freeze', crRefreshTTSPlaybackState);
window.addEventListener('focus', crBumpTTSPlaybackState);
document.addEventListener('pointerdown', crBumpTTSPlaybackState, { passive: true });
document.addEventListener('keydown', crBumpTTSPlaybackState);

// ── 音乐卡片 ──
let crMusicCards = {}; // { msgId: [{ id, name, artist, cover, audio_url }] }

// ── 密语胶囊 ──
function crToyLabel(cmd) {
  const c = String(cmd || '').trim().toUpperCase();
  if (c === 'STOP' || c === '0') return '❤️ 停止';
  const n = parseInt(c);
  return (n >= 1 && n <= 9) ? `❤️ ${CR_TOY_PNAMES[n - 1]}` : `❤️ ${cmd}`;
}

function crToyCommandsFromAttachments(atts) {
  if (!Array.isArray(atts)) return [];
  return atts
    .filter(item => item && typeof item === 'object' && item.type === 'toy')
    .flatMap(item => Array.isArray(item.commands) ? item.commands : (item.command ? [item.command] : []));
}

function renderToyAttachments(atts) {
  const commands = crToyCommandsFromAttachments(atts);
  if (!commands.length) return '';
  return commands.map(cmd => `<div class="toy-capsule" data-toy-command="${esc(String(cmd))}">${esc(crToyLabel(cmd))}</div>`).join('');
}

function crShowToyCapsule(msgId, commands) {
  if (!msgId || !commands || !commands.length) return;
  const row = document.querySelector(`[data-msg-id="${msgId}"]`) || document.getElementById(`streaming-${msgId}`);
  if (!row) return;
  const msgContent = row.querySelector('.msg-content');
  if (!msgContent) return;
  commands.forEach(cmd => {
    const c = String(cmd || '').trim().toUpperCase();
    if (!c) return;
    if (msgContent.querySelector(`.toy-capsule[data-toy-command="${c}"]`)) return;
    const pill = document.createElement('div');
    pill.className = 'toy-capsule';
    pill.dataset.toyCommand = c;
    pill.textContent = crToyLabel(cmd);
    msgContent.appendChild(pill);
  });
  scrollToBottom();
}

async function crHandleToyCommand(data) {
  if (!data || !data.commands || !data.commands.length) return;
  const msgId = data.msg_id || '';
  const commands = data.commands.map(c => String(c || '').trim().toUpperCase()).filter(Boolean);
  if (!commands.length) return;
  const key = `${msgId}:${commands.join('|')}`;
  const alreadyHandled = crHandledToyEvents.has(key);
  if (!alreadyHandled) {
    crHandledToyEvents.add(key);
    try {
      if (window.opener && window.opener.toyExecCmd) {
        commands.forEach(c => window.opener.toyExecCmd(c));
      } else if (window.parent && window.parent !== window && window.parent.toyExecCmd) {
        commands.forEach(c => window.parent.toyExecCmd(c));
      }
    } catch(e) {}
    if (typeof toyExecCmd === 'function') commands.forEach(c => toyExecCmd(c));
  }
  crShowToyCapsule(msgId, commands);
}

let crMusicPresenceMeta = { source: 'chatroom_card', trackId: '', externalId: '', title: '', artist: '' };

function crMusicCardById(songId) {
  const wanted = String(songId);
  for (const cards of Object.values(crMusicCards)) {
    const song = (cards || []).find(item => item && String(item.id) === wanted);
    if (song) return song;
  }
  return null;
}

function bindChatroomMusicPresence(audio) {
  if (!window.MusicPresence || !audio) return;
  MusicPresence.bind(audio, () => crMusicPresenceMeta);
}

function crRenderMusicCards(msgId) {
  const cards = crMusicCards[msgId];
  if (!cards || !cards.length) return;
  const row = document.querySelector(`[data-msg-id="${msgId}"]`) || document.getElementById(`streaming-${msgId}`);
  if (!row) return;
  row.querySelectorAll('.music-capsule').forEach(e => e.style.display = 'none');
  row.querySelectorAll('.music-cards-container').forEach(e => e.remove());
  const container = document.createElement('div');
  container.className = 'music-cards-container';
  cards.forEach(song => { container.innerHTML += crBuildMusicCardHtml(song); });
  const msgContent = row.querySelector('.msg-content');
  if (msgContent) msgContent.appendChild(container);
}

function crBuildMusicCardHtml(song) {
  const cover = song.cover ? esc(song.cover) : '';
  const coverImg = cover
    ? `<img class="music-cover" src="${cover}" alt="">`
    : `<div class="music-cover" style="display:flex;align-items:center;justify-content:center;font-size:20px;color:var(--text3)">🎵</div>`;
  const name = esc(song.name || '未知歌曲');
  const artist = esc(song.artist || '未知歌手');
  const songId = song.id;
  const onlineBtn = `<button class="music-btn secondary" onclick="crPlayMusicOnline(${songId})">▶ 在线播放</button>`;
  return `
    <div class="music-card">
      ${coverImg}
      <div class="music-info">
        <div class="music-name">${name}</div>
        <div class="music-artist">${artist}</div>
        <div class="music-btns">
          <button class="music-btn primary" onclick="crOpenInNetease(${songId})">🎶 网易云</button>
          ${onlineBtn}
        </div>
      </div>
    </div>`;
}

function crOpenInNetease(songId) {
  window.open('https://music.163.com/song?id=' + songId, '_blank');
}

function crPlayMusicOnline(songId) {
  let wrap = document.getElementById('crGlobalMusicWrap');
  if (!wrap) {
    wrap = document.createElement('div');
    wrap.id = 'crGlobalMusicWrap';
    wrap.style.cssText = 'position:fixed;top:calc(max(34px, env(safe-area-inset-top, 0px)) + 48px);left:0;right:0;z-index:999;display:none;align-items:center;gap:8px;background:var(--surface,#1e1e1e);padding:0 12px;height:36px;box-shadow:0 2px 8px rgba(0,0,0,0.25);border-bottom:1px solid var(--border,#333);';

    const playBtn = document.createElement('button');
    playBtn.id = 'crMusicPlayBtn';
    playBtn.textContent = '⏸';
    playBtn.style.cssText = 'background:none;border:none;font-size:16px;cursor:pointer;color:var(--text,#eee);padding:0 4px;line-height:1;flex-shrink:0;';

    const bar = document.createElement('input');
    bar.id = 'crMusicBar';
    bar.type = 'range'; bar.min = 0; bar.max = 1000; bar.value = 0;
    bar.style.cssText = 'flex:1;height:4px;accent-color:#e53935;cursor:pointer;';

    const volWrap = document.createElement('span');
    volWrap.style.cssText = 'display:flex;align-items:center;gap:2px;flex-shrink:0;';
    const volIcon = document.createElement('span');
    volIcon.textContent = '🔉';
    volIcon.style.cssText = 'font-size:13px;cursor:pointer;user-select:none;';
    const volBar = document.createElement('input');
    volBar.id = 'crMusicVol';
    volBar.type = 'range'; volBar.min = 0; volBar.max = 100;
    volBar.value = localStorage.getItem('musicVolume') ?? 50;
    volBar.style.cssText = 'width:52px;height:4px;accent-color:#ff9800;cursor:pointer;';

    const audio = document.createElement('audio');
    audio.id = 'crMusicAudio';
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
      audio.pause(); audio.currentTime = 0; audio.src = ''; wrap.style.display = 'none'; bar.value = 0;
    };

    wrap.appendChild(playBtn);
    wrap.appendChild(bar);
    wrap.appendChild(volWrap);
    wrap.appendChild(audio);
    wrap.appendChild(closeBtn);
    document.body.appendChild(wrap);
  }
  const audio = document.getElementById('crMusicAudio');
  const song = crMusicCardById(songId) || {};
  crMusicPresenceMeta = {
    source: 'chatroom_card',
    trackId: String(songId),
    externalId: String(songId),
    title: song.name || '',
    artist: song.artist || '',
  };
  bindChatroomMusicPresence(audio);
  audio.src = '/api/music/stream/' + songId;
  wrap.style.display = 'flex';
  document.getElementById('crMusicBar').value = 0;
  document.getElementById('crMusicPlayBtn').textContent = '⏸';
  audio.play().catch(() => {});
}

function crEnqueueTTSChunk(msgId, seq, url, createdAt, targetClientId, text = "", expressive = false, parentMsgId = "") {
  const voiceCallActive = !!(window.VoiceCall && window.VoiceCall.isActive && window.VoiceCall.isActive());
  if (!expressive && !crTtsEnabled && !voiceCallActive) return;
  if (parentMsgId && crSuppressedTTSMsgIds.has(parentMsgId)) return;
  const key = `${msgId}:${seq}`;
  if (crSeenTTSChunks.has(key)) return;
  if (!crShouldAcceptTTSMsg(msgId, createdAt, targetClientId)) return;
  crSeenTTSChunks.add(key);
  _ttsEngine.enqueue(msgId, seq, url, text);
}

async function crPlayNextTTSChunk() {
  if (!_ttsEngine.playing) _ttsEngine._next();
}

function crFinishTTSForMsg(msgId, createdAt, targetClientId) {
  if (targetClientId && targetClientId !== crAmbientClientId) return;
  const ts = Number(createdAt || 0);
  if (crSuppressedTTSMsgIds.has(msgId) || (ts && ts < crTtsAcceptAfter)) {
    return;
  }
  if (crSeenTTSDone.has(msgId)) return;
  crSeenTTSDone.add(msgId);
  _ttsEngine.finish(msgId);
}

window.ChatroomVoiceCallAdapter = {
  getDefaultSpeakerName() {
    return crName(crDirectPartner() || "aion");
  },
  getSpeakerName(sender) {
    return crName(sender || crDirectPartner() || "aion");
  },
  speakerForMessage(msgId) {
    return crSenderForTTSMsg(msgId);
  },
  interruptTTS(msgId) {
    const activeMsgId = msgId || _ttsEngine.playOrder[0] || "";
    window.VoiceCall?.reportInterruption?.({
      surface: "chatroom",
      targetId: currentRoom?.id || "",
      msgId: activeMsgId,
      chunkQueues: _ttsEngine.chunkQueues,
      playOrder: _ttsEngine.playOrder,
    });
    crSuppressTTSMsg(activeMsgId);
    crStopTTS();
  },
  async sendText(text, meta = null) {
    if (!crRequireModels()) return;
    const content = String(text || "").trim();
    if (!content) return;
    if (!currentRoom) throw new Error("请先选择聊天室");
    let waited = 0;
    while ((isSending || isAiChatting || isReplyOnce) && waited < 10000) {
      await new Promise(resolve => setTimeout(resolve, 200));
      waited += 200;
    }
    if (isSending || isAiChatting || isReplyOnce) throw new Error("上一轮回复仍在进行");

    const generation = _crControl.begin(currentRoom.id);
    isSending = true;
    crShowGenerationStop();
    playSend();
    const localRow = appendMessage({ sender: "user", content, created_at: Date.now() / 1000, attachments: [] });
    if (localRow) localRow.dataset.localEcho = "1";
    try {
      const resp = await _crControl.fetch(generation, `${API}/rooms/${currentRoom.id}/send`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          content,
          model: chatroomModel,
          connor_model: chatroomConnorModel,
          attachments: [],
          tts_enabled: true,
          tts_aion_voice: crTtsAionVoice,
          tts_connor_voice: crTtsConnorVoice,
          whisper_mode: crWhisperMode,
          voice_call: true,
          voice_prosody: meta?.prosody || null
        }),
      });
      await consumeChatroomSSE(resp);
    } finally {
      if (_crControl.isCurrent(generation)) {
        isSending = false;
        crShowGenerationSend();
        endStreamingBubble();
        crRefocusComposerAfterSend();
        _crControl.finish(generation);
      }
    }
  }
};

function crStopTTS() {
  window.AionTtsAudio?.stopAutoPlayback?.();
  _ttsEngine.stop();
}

// ── TTS 重听 ──
let crReplayAudio = crCreateHiddenAudio();
let crReplayChunks = [];
let crReplayIdx = 0;
let crReplayToken = 0;
let crReplayDiscoverPromise = null;
let crReplayAudit = null;

async function crReplayTTS(msgId, triggerBtn = null) {
  const btn = triggerBtn || document.querySelector(`[data-msg-id="${msgId}"] .tts-replay-btn`);
  // 正在播放则停止
  if (btn && btn.classList.contains('playing')) {
    crReplayAudio.pause(); crReplayAudio.src = ''; crReplayChunks = [];
    btn.classList.remove('playing');
    btn.classList.remove('synthesizing');
    btn.title = '重听语音';
    crReplayToken++;
    crReplayDiscoverPromise = null;
    crAmbientResumeAfterTts(500);
    return;
  }
  if (btn && btn.classList.contains('synthesizing')) return;
  crReplayAudio.pause(); crReplayChunks = [];
  document.querySelectorAll('.tts-replay-btn.playing').forEach(b => b.classList.remove('playing'));
  document.querySelectorAll('.tts-replay-btn.synthesizing').forEach(b => {
    b.classList.remove('synthesizing');
    b.title = '重听语音';
  });

  const token = ++crReplayToken;
  crReplayDiscoverPromise = null;
  crReplayAudit = { msgId, complete: false, local: false, heard: new Set() };
  const local = window.AionTtsReplayPlaylist?.offline?.(msgId);
  if (local?.length && typeof crReplayAudio.playLocal === 'function') {
    crReplayAudit.complete = crReplayAudit.local = true;
    crReplayAudio.beginSpeech?.();
    crReplayChunks = local;
    crReplayIdx = 0;
    if (btn) btn.classList.add('playing');
    crAmbientPauseForTts();
    _crPlayReplayChunk(btn, token);
    return;
  }
  // 点按瞬间解锁音频，避免 await 合成后丢失浏览器播放许可。
  if (window.AionOfflineChat?.isOffline?.()) {
    toast('这条朗读没有完整缓存在手机上');
    return;
  }
  if (!crReplayAudio.isNativeAudio) try {
    crReplayAudio.muted = true;
    crReplayAudio.src = 'data:audio/wav;base64,UklGRigAAABXQVZFZm10IBIAAAABAAEARKwAAIhYAQACABAAAABkYXRhAgAAAAEA';
    await crReplayAudio.play().catch(() => {});
    crReplayAudio.pause();
    crReplayAudio.muted = false;
    crReplayAudio.removeAttribute('src');
    crReplayAudio.load();
  } catch (e) {}

  if (token !== crReplayToken) return;
  let hasCache = false;
  try {
    const head = await fetch(`/api/tts/audio/${msgId}_s0`, { method: 'HEAD' });
    hasCache = !!head.ok;
  } catch (e) { hasCache = false; }
  if (token !== crReplayToken) return;

  if (!hasCache) {
    if (btn) {
      btn.classList.add('synthesizing');
      btn.title = '正在合成语音…';
    }
    try {
      const msg = crMessagesById[msgId] || {};
      const sender = crSenderForTTSMsg(msgId);
      const voice = sender === 'connor'
        ? (crTtsConnorVoice || crTtsAionVoice || '')
        : (crTtsAionVoice || crTtsConnorVoice || '');
      const text = String(msg.content || '').replace(/<meta>[\s\S]*?<\/meta>/g, '').trim();
      const resp = await fetch('/api/tts/ensure', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ msg_id: msgId, text, voice, sender }),
      });
      const data = await resp.json().catch(() => ({}));
      if (token !== crReplayToken) return;
      if (!resp.ok || !data.ok) {
        if (btn) { btn.classList.remove('synthesizing'); btn.title = '重听语音'; }
        try { toast(data.error || data.detail || '语音合成失败'); } catch (e) {}
        return;
      }
    } catch (e) {
      if (btn) { btn.classList.remove('synthesizing'); btn.title = '重听语音'; }
      try { toast('语音合成失败：' + (e.message || e)); } catch (err) {}
      return;
    }
    if (btn) { btn.classList.remove('synthesizing'); btn.title = '重听语音'; }
  }
  if (token !== crReplayToken) return;

  crReplayChunks = [`/api/tts/audio/${msgId}_s0`];
  crReplayIdx = 0;
  if (btn) btn.classList.add('playing');
  crAmbientPauseForTts();

  _crPlayReplayChunk(btn, token);

  crReplayDiscoverPromise = crDiscoverReplayChunks(msgId).then(chunks => {
    if (token === crReplayToken && chunks.length) {
      crReplayAudit.complete = true;
      crReplayChunks = chunks;
      crReplayAudio.prefetch?.(chunks.slice(crReplayIdx, crReplayIdx + 3));
    }
    return chunks;
  }).catch(() => []);
}

async function crDiscoverReplayChunks(msgId) {
  if (window.AionTtsReplayPlaylist) return window.AionTtsReplayPlaylist.load(msgId, () => crDiscoverLegacyReplayChunks(msgId));
  return crDiscoverLegacyReplayChunks(msgId);
}

async function crDiscoverLegacyReplayChunks(msgId) {
  const chunks = [];
  for (let i = 0; i < 120; i++) {
    const resp = await fetch(`/api/tts/audio/${msgId}_s${i}`, { method: 'HEAD' });
    if (resp.status === 404) return chunks;
    if (!resp.ok) throw new Error('语音分段加载失败');
    chunks.push(`/api/tts/audio/${msgId}_s${i}`);
  }
  return chunks;
}

function crFinishReplay(btn) {
  crReplayAudio.endSpeech?.();
  const audit = crReplayAudit;
  if (audit?.complete && crReplayChunks.every(url => audit.heard.has(url))) {
    window.AionTtsReplayPlaylist?.rememberHeard?.(audit.msgId, crReplayChunks);
  }
  crReplayAudit = null;
  if (btn) btn.classList.remove('playing');
  crReplayDiscoverPromise = null;
  crAmbientResumeAfterTts();
}

function _crPlayReplayChunk(btn, token = crReplayToken) {
  if (token !== crReplayToken) return;
  if (crReplayIdx >= crReplayChunks.length) {
    if (crReplayDiscoverPromise) {
      const pending = crReplayDiscoverPromise;
      crReplayDiscoverPromise = null;
      pending.then(() => {
        if (token !== crReplayToken) return;
        if (crReplayIdx < crReplayChunks.length) _crPlayReplayChunk(btn, token);
        else crFinishReplay(btn);
      }).catch(() => crFinishReplay(btn));
      return;
    }
    crFinishReplay(btn);
    return;
  }
  const url = crReplayChunks[crReplayIdx];
  const localOnly = crReplayAudit?.local;
  crReplayAudio.src = url;
  if (!localOnly) crReplayAudio.prefetch?.(crReplayChunks.slice(crReplayIdx, crReplayIdx + 3));
  crReplayAudio.onended = () => {
    if (token !== crReplayToken) return;
    crReplayAudit?.heard.add(url);
    crReplayIdx++;
    _crPlayReplayChunk(btn, token);
  };
  crReplayAudio.onerror = () => {
    if (token !== crReplayToken) return;
    if (localOnly) {
      crFinishReplay(btn);
      if (typeof toast === 'function') toast('这条本地语音已被清理或无法播放');
      return;
    }
    crReplayIdx++;
    _crPlayReplayChunk(btn, token);
  };
  (localOnly ? crReplayAudio.playLocal() : crReplayAudio.play()).catch((err) => {
    if (token !== crReplayToken) return;
    crReportAudioPlayFailure('replay chunk', err, crReplayAudio);
    crFinishReplay(btn);
  });
}

function onTtsToggleChange() {
  crTtsEnabled = document.getElementById('setTtsEnabled').checked;
  crTtsAcceptAfter = Date.now() / 1000;
  crTtsPlaybackActiveAt = crTtsAcceptAfter;
  if (!crTtsEnabled) crStopTTS();
  // 持久化到服务端，所有窗口共享
  api('/config', { method: 'PUT', body: JSON.stringify({ tts_enabled: crTtsEnabled }) }).catch(() => {});
  crSendTTSState();
}

function onWhisperToggleChange() {
  crWhisperMode = !!document.getElementById('setWhisperMode')?.checked;
}

function crApplyTTSVoices(data) {
  const aionSel = document.getElementById('setTtsAionVoice');
  const connorSel = document.getElementById('setTtsConnorVoice');
  if (!aionSel || !connorSel) return;
  if (window.TTSVoices) {
    window.TTSVoices.populate(aionSel, data?.voices || [], crTtsAionVoice);
    window.TTSVoices.populate(connorSel, data?.voices || [], crTtsConnorVoice);
    return;
  }
  if (data?.voices && data.voices.length > 0) {
    const opts = data.voices.map(v => ({ uri: v.uri, name: v.customName || v.uri || 'Unknown' }));
    aionSel.innerHTML = opts.map(o =>
      `<option value="${o.uri}" ${o.uri === crTtsAionVoice ? 'selected' : ''}>${o.name}</option>`
    ).join('');
    connorSel.innerHTML = opts.map(o =>
      `<option value="${o.uri}" ${o.uri === crTtsConnorVoice ? 'selected' : ''}>${o.name}</option>`
    ).join('');
  } else if (!aionSel.options.length || !connorSel.options.length) {
    aionSel.innerHTML = '<option value="">无可用音色</option>';
    connorSel.innerHTML = '<option value="">无可用音色</option>';
  }
}

async function crLoadTTSVoices() {
  try {
    const cached = JSON.parse(localStorage.getItem(CR_TTS_VOICES_CACHE_KEY) || 'null');
    if (cached?.data) crApplyTTSVoices(cached.data);
  } catch(e) {}
  try {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 10000);
    const resp = await fetch('/api/tts/voices', { signal: controller.signal });
    clearTimeout(timer);
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    crApplyTTSVoices(data);
    localStorage.setItem(CR_TTS_VOICES_CACHE_KEY, JSON.stringify({ savedAt: Date.now(), data }));
  } catch(e) {
    console.error('加载TTS音色失败:', e);
  }
}

// ── DOM ──
const roomListEl = document.getElementById('roomList');
const messagesEl = document.getElementById('messages');

// ── 消息分页状态 ──
let oldestMsgTs = null;   // 当前已加载的最早消息时间戳
let oldestMsgId = ""; // 本机分页时区分同一秒的消息
let newestMsgTs = null;   // 当前已加载的最新消息时间戳
let newestMsgId = ""; // 向下分页时区分同一秒的消息
let noMoreMessages = false; // 是否已加载全部历史
let loadingOlder = false; // 防重复加载锁
const composer = document.getElementById('composer');
const inputEl = document.getElementById('input');
const sendBtn = document.getElementById('sendBtn');
const roomTitleEl = document.getElementById('roomTitle');
const menuBtn = document.getElementById('menuBtn');
const sidebar = document.getElementById('sidebar');
const backdrop = document.getElementById('sidebarBackdrop');
const aiChatBtn = document.getElementById('aiChatBtn');
const replyAionBtn = document.getElementById('replyAionBtn');
const replyConnorBtn = document.getElementById('replyConnorBtn');
const toastEl = document.getElementById('toast');
const chatSearchPanel = document.getElementById('chatSearchPanel');
const chatSearchForm = document.getElementById('chatSearchForm');
const chatSearchInput = document.getElementById('chatSearchInput');
const chatSearchMeta = document.getElementById('chatSearchMeta');
const chatSearchResults = document.getElementById('chatSearchResults');
let chatSearchKeyword = '';

function crShouldAutoFocusComposer() {
  const isCoarsePointer = !!(window.matchMedia && window.matchMedia('(pointer: coarse)').matches);
  const hasTouch = (navigator.maxTouchPoints || 0) > 0;
  const isNarrow = window.innerWidth <= 768;
  return !(isCoarsePointer || hasTouch || isNarrow);
}

function crRefocusComposerAfterSend() {
  if (!crShouldAutoFocusComposer()) return;
  inputEl?.focus();
}

// ══════════════════════════════════════════════════
//  工具函数
// ══════════════════════════════════════════════════

function toast(msg, ms = 2000) {
  toastEl.textContent = msg;
  toastEl.classList.add('show');
  setTimeout(() => toastEl.classList.remove('show'), ms);
}

function timeStr(ts) {
  const d = new Date(ts * 1000);
  const now = new Date();
  const diffMs = now - d;
  const time = String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0');
  if (diffMs > 12 * 60 * 60 * 1000) {
    return d.getFullYear() + '-' + (d.getMonth() + 1) + '-' + d.getDate() + ' ' + time;
  }
  return time;
}

function isNearBottom() {
  return messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight < 100;
}

function scrollToBottom(force = false) {
  if (messagesEl.querySelector('.ai-text-editing')) return;
  if (force || isNearBottom()) {
    messagesEl.scrollTop = messagesEl.scrollHeight;
  }
}

// 滚动到顶部自动加载更早消息，历史切片滑到底部自动加载更新消息
messagesEl.addEventListener('scroll', () => {
  if (typeof crHistoryPager !== 'undefined') {
    crHistoryPager.handleScroll();
    return;
  }
  if (messagesEl.scrollTop < 80) {
    loadOlderMessages();
  }
});

function resizeInput() {
  inputEl.style.height = 'auto';
  inputEl.style.height = Math.min(inputEl.scrollHeight, 120) + 'px';
}

let inputResizeFrame = null;

function scheduleInputResize() {
  if (inputResizeFrame !== null) return;
  inputResizeFrame = requestAnimationFrame(() => {
    inputResizeFrame = null;
    resizeInput();
  });
}

function cancelPendingInputResize() {
  if (inputResizeFrame === null) return;
  cancelAnimationFrame(inputResizeFrame);
  inputResizeFrame = null;
}

window.addEventListener('pagehide', cancelPendingInputResize);

// ══════════════════════════════════════════════════
//  API 调用
// ══════════════════════════════════════════════════

async function api(path, opts = {}) {
  const archive = window.AionOfflineChat;
  const method = (opts.method || 'GET').toUpperCase();
  if (method === 'GET' && archive?.handles?.(API + path)) {
    return archive.read(API + path, () => fetchRoomApi(path, {...opts, timeoutMs: Math.min(opts.timeoutMs || 4500, 4500)}));
  }
  if (archive?.isOffline?.()) {
    if (method === 'GET' && path === '/config') return {};
    throw new Error('当前离线，此操作需要连到小家');
  }
  return fetchRoomApi(path, opts);
}

async function fetchRoomApi(path, opts) {
  const timeoutMs = Number(opts.timeoutMs || 15000);
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  const fetchOpts = { ...opts };
  delete fetchOpts.timeoutMs;
  try {
    const resp = await fetch(API + path, {
      ...fetchOpts,
      headers: { 'Content-Type': 'application/json', ...(fetchOpts.headers || {}) },
      signal: controller.signal,
    });
    const text = await resp.text();
    let payload = null;
    if (text) {
      try { payload = JSON.parse(text); }
      catch(e) { payload = { detail: text }; }
    }
    if (!resp.ok) {
      const error = new Error(payload?.detail || payload?.error || `请求失败 (${resp.status})`);
      error.status = resp.status;
      throw error;
    }
    return payload;
  } catch(e) {
    if (e?.name === 'AbortError') throw new Error('网络响应超时，请稍后重试');
    throw e;
  } finally {
    clearTimeout(timer);
  }
}

function crAmbientSetLocalArmed(armed) {
  crAmbientLocalArmed = !!armed;
  localStorage.setItem(CR_AMBIENT_LOCAL_ARMED_KEY, crAmbientLocalArmed ? '1' : '0');
  crAmbientUpdateToggleView();
}

function crAmbientUpdateToggleView() {
  const enabledEl = document.getElementById('setAmbientVoiceEnabled');
  if (enabledEl) enabledEl.checked = !!(crAmbientVoiceEnabled && crAmbientLocalArmed);
}

function crAmbientNativeBridge() {
  try {
    if (typeof _getNativeBridge === 'function') return _getNativeBridge('AionAudio');
  } catch(e) {}
  return null;
}

function crAmbientIsMobileLike() {
  return /Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent || '');
}

function crAmbientSourceInfo() {
  if (crAmbientNativeBridge()) return { source: 'android_native', label: '手机麦克风' };
  if (crAmbientIsMobileLike()) return { source: 'phone_browser', label: '手机麦克风' };
  return { source: 'desktop_browser', label: '电脑麦克风' };
}

function crAmbientOwnerLabel(listener = crAmbientOwner) {
  if (!listener || !listener.active) return '';
  return listener.label || (listener.source && listener.source.includes('phone') ? '手机麦克风' : '电脑麦克风');
}

function crAmbientDesired() {
  return !crPeerDmSelected && crAmbientVoiceEnabled && crAmbientLocalArmed
    && !!currentRoom && currentRoom.type === 'group'
    && (typeof crRoomAccess !== 'function' || crRoomAccess(currentRoom) === 'full');
}

function crAmbientIsCapturing() {
  return !!crAmbientStream || !!crAmbientUseNative;
}

function crAmbientApplyListenerState(listener) {
  crAmbientOwner = listener || null;
  const active = !!listener?.active;
  const owned = active && listener.client_id === crAmbientClientId;
  crAmbientOwned = owned;
  if (active && !owned) {
    const wasArmed = crAmbientLocalArmed || crAmbientIsCapturing();
    crAmbientSetLocalArmed(false);
    crAmbientStopHeartbeat();
    crAmbientStop(false);
    crAmbientSetStatus(`${crAmbientOwnerLabel(listener)}侦听中`, 'warn');
    crAmbientUpdateToggleView();
    if (wasArmed) toast(`${crAmbientOwnerLabel(listener)}已接管环境侦听`);
    return;
  }
  if (!active) {
    crAmbientOwned = false;
    if (crAmbientDesired()) {
      crAmbientSyncRunning();
    } else if (crAmbientVoiceEnabled && !crAmbientLocalArmed) {
      crAmbientSetStatus('本端未开启', 'warn');
    }
    crAmbientUpdateToggleView();
  }
}

async function crAmbientClaim(takeover = false) {
  if (!crAmbientDesired() || crAmbientClaimInFlight) return false;
  crAmbientClaimInFlight = true;
  const src = crAmbientSourceInfo();
  try {
    const resp = await fetch(`${API}/ambient-voice/claim`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        client_id: crAmbientClientId,
        room_id: currentRoom?.id || '',
        source: src.source,
        label: src.label,
        takeover,
      }),
    });
    const result = await resp.json();
    if (result.claimed) {
      crAmbientOwner = result.listener;
      crAmbientOwned = true;
      if (!crAmbientDesired()) {
        await crAmbientRelease();
        return false;
      }
      crAmbientStartHeartbeat();
      crAmbientUpdateToggleView();
      return true;
    }
    crAmbientOwned = false;
    crAmbientOwner = result.listener || null;
    crAmbientStopHeartbeat();
    crAmbientStop(false);
    if (result.reason === 'occupied' && crAmbientOwner?.active) {
      crAmbientSetLocalArmed(false);
      crAmbientSetStatus(`${crAmbientOwnerLabel(crAmbientOwner)}侦听中`, 'warn');
    } else if (result.reason === 'disabled') {
      crAmbientSetLocalArmed(false);
      crAmbientSetStatus('关闭', '');
    } else {
      crAmbientSetStatus('待启动', 'warn');
    }
    crAmbientUpdateToggleView();
  } catch (e) {
    console.warn('[AmbientVoice] claim failed:', e);
    crAmbientOwned = false;
    crAmbientSetStatus('认领失败', 'err');
    crAmbientUpdateToggleView();
  } finally {
    crAmbientClaimInFlight = false;
  }
  return false;
}

function crAmbientStartHeartbeat() {
  if (crAmbientHeartbeatTimer) return;
  crAmbientHeartbeatTimer = setInterval(() => {
    if (crAmbientDesired()) crAmbientClaim(false);
    else crAmbientStopHeartbeat();
  }, 7000);
}

function crAmbientStopHeartbeat() {
  if (!crAmbientHeartbeatTimer) return;
  clearInterval(crAmbientHeartbeatTimer);
  crAmbientHeartbeatTimer = null;
}

async function crAmbientRelease() {
  crAmbientStopHeartbeat();
  const owned = crAmbientOwned;
  crAmbientOwned = false;
  crAmbientOwner = null;
  crAmbientUpdateToggleView();
  if (!owned) return;
  try {
    await fetch(`${API}/ambient-voice/release`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ client_id: crAmbientClientId }),
    });
  } catch (e) {
    console.warn('[AmbientVoice] release failed:', e);
  }
}

async function crAmbientRefreshListenerState() {
  try {
    const resp = await fetch(`${API}/ambient-voice/listener`);
    const result = await resp.json();
    if (result.listener) crAmbientApplyListenerState(result.listener);
  } catch (e) {
    console.warn('[AmbientVoice] listener state failed:', e);
  }
}

function crAmbientPauseForTts() {
  if (crAmbientTtsResumeTimer) {
    clearTimeout(crAmbientTtsResumeTimer);
    crAmbientTtsResumeTimer = null;
  }
  if (crAmbientResumeRetryTimer) {
    clearTimeout(crAmbientResumeRetryTimer);
    crAmbientResumeRetryTimer = null;
  }
  if (!crAmbientDesired() || !crAmbientOwned) return;
  crAmbientPausedForTts = true;
  crAmbientStop(false);
  crAmbientTranscriptBuffer = [];
  crAmbientWakePendingUntil = 0;
  crAmbientUpdateBufferView();
  crAmbientSetStatus('TTS播放中', 'warn');
}

function crAmbientScheduleResumeRetry(attempt = 1) {
  if (crAmbientResumeRetryTimer) clearTimeout(crAmbientResumeRetryTimer);
  if (attempt > 4) {
    if (crAmbientDesired() && crAmbientOwned && !crAmbientIsCapturing()) crAmbientSetStatus('待启动', 'warn');
    return;
  }
  crAmbientResumeRetryTimer = setTimeout(async () => {
    crAmbientResumeRetryTimer = null;
    if (crAmbientPausedForTts || _ttsEngine?.playing) return;
    if (!crAmbientDesired() || !crAmbientOwned || crAmbientIsCapturing()) return;
    crAmbientSetStatus('恢复侦听中', 'warn');
    await crAmbientSyncRunning({ resumeAfterTts: true });
    if (crAmbientDesired() && crAmbientOwned && !crAmbientIsCapturing()) {
      crAmbientScheduleResumeRetry(attempt + 1);
    }
  }, attempt === 1 ? 450 : 900);
}

function crAmbientResumeAfterTts(delayMs = 1200) {
  if (!crAmbientPausedForTts) return;
  if (_ttsEngine?.playing) return;
  if (typeof crReplayAudio !== 'undefined' && crReplayAudio && !crReplayAudio.paused && !crReplayAudio.ended) return;
  if (crAmbientTtsResumeTimer) clearTimeout(crAmbientTtsResumeTimer);
  crAmbientTtsResumeTimer = setTimeout(async () => {
    crAmbientTtsResumeTimer = null;
    if (!crAmbientPausedForTts) return;
    crAmbientPausedForTts = false;
    if (crAmbientDesired() && crAmbientOwned) {
      crAmbientSetStatus('恢复侦听中', 'warn');
      await crAmbientSyncRunning({ resumeAfterTts: true });
      if (!crAmbientIsCapturing()) crAmbientScheduleResumeRetry();
    }
  }, delayMs);
}

function crAmbientSetStatus(text, cls = '') {
  const el = document.getElementById('crAmbientVoiceStatus');
  if (!el) return;
  el.textContent = text;
  el.className = `ambient-voice-status ${cls}`.trim();
}

function crAmbientBufferText() {
  return crAmbientTranscriptBuffer.join('\n').trim();
}

function crAmbientUpdateBufferView() {
  const metaEl = document.getElementById('crAmbientBufferMeta');
  const previewEl = document.getElementById('crAmbientBufferPreview');
  const toggleEl = document.getElementById('crAmbientBufferToggle');
  const text = crAmbientBufferText();
  const chars = crAmbientTranscriptBuffer.join('').length;
  const count = crAmbientTranscriptBuffer.length;
  if (metaEl) metaEl.textContent = `${chars} 字 / ${count} 段`;
  if (toggleEl) toggleEl.textContent = crAmbientBufferExpanded ? '收起' : '查看';
  if (!previewEl) return;
  previewEl.classList.toggle('show', crAmbientBufferExpanded);
  previewEl.classList.toggle('empty', !text);
  previewEl.textContent = text || '暂无待检查片段';
}

function crToggleAmbientBufferView() {
  crAmbientBufferExpanded = !crAmbientBufferExpanded;
  crAmbientUpdateBufferView();
}

function crClearAmbientBuffer() {
  crAmbientTranscriptBuffer = [];
  crAmbientWakePendingUntil = 0;
  crAmbientUpdateBufferView();
  if (crAmbientCanRun()) crAmbientSetStatus('侦听中', 'on');
  toast('待检查片段已清空');
}

function crAmbientReadInputs(options = {}) {
  const wakeWord = (document.getElementById('setAmbientWakeWord')?.value || crAmbientWakeWord || '').trim();
  const stopWord = (document.getElementById('setAmbientStopWord')?.value || crAmbientStopWord || '').trim();
  const minChars = parseInt(document.getElementById('setAmbientMinChars')?.value || crAmbientMinChars, 10);
  const intervalSec = parseInt(document.getElementById('setAmbientIntervalSec')?.value || crAmbientIntervalSec, 10);
  const enabled = options.enabledOverride !== undefined ? !!options.enabledOverride : !!crAmbientVoiceEnabled;
  return {
    ambient_voice_enabled: enabled,
    ambient_voice_wake_word: wakeWord || '现在立刻唤醒',
    ambient_voice_stop_word: stopWord || '结束立刻唤醒',
    ambient_voice_min_chars: Math.max(80, Math.min(2000, Number.isFinite(minChars) ? minChars : 500)),
    ambient_voice_interval_seconds: Math.max(20, Math.min(600, Number.isFinite(intervalSec) ? intervalSec : 120)),
    ambient_voice_cooldown_seconds: crAmbientCooldownSec || 180,
  };
}

function crApplyAmbientVoiceConfig(cfg = {}) {
  crAmbientVoiceEnabled = !!cfg.ambient_voice_enabled;
  crAmbientWakeWord = (cfg.ambient_voice_wake_word || '现在立刻唤醒').trim() || '现在立刻唤醒';
  crAmbientStopWord = (cfg.ambient_voice_stop_word || '结束立刻唤醒').trim() || '结束立刻唤醒';
  crAmbientMinChars = Math.max(80, Math.min(2000, parseInt(cfg.ambient_voice_min_chars || 500, 10)));
  crAmbientIntervalSec = Math.max(20, Math.min(600, parseInt(cfg.ambient_voice_interval_seconds || 120, 10)));
  crAmbientCooldownSec = Math.max(30, Math.min(1800, parseInt(cfg.ambient_voice_cooldown_seconds || 180, 10)));
  const enabledEl = document.getElementById('setAmbientVoiceEnabled');
  const wakeEl = document.getElementById('setAmbientWakeWord');
  const stopEl = document.getElementById('setAmbientStopWord');
  const minEl = document.getElementById('setAmbientMinChars');
  const intervalEl = document.getElementById('setAmbientIntervalSec');
  crAmbientUpdateToggleView();
  if (wakeEl) wakeEl.value = crAmbientWakeWord;
  if (stopEl) stopEl.value = crAmbientStopWord;
  if (minEl) minEl.value = crAmbientMinChars;
  if (intervalEl) intervalEl.value = crAmbientIntervalSec;
  crAmbientSetStatus(
    crAmbientVoiceEnabled ? (crAmbientLocalArmed ? (crAmbientIsCapturing() ? '侦听中' : '待启动') : '本端未开启') : '关闭',
    crAmbientVoiceEnabled ? (crAmbientLocalArmed ? 'warn' : 'warn') : ''
  );
  crAmbientUpdateBufferView();
}

async function crSaveAmbientVoiceSettings(options = {}) {
  const next = crAmbientReadInputs(options);
  crAmbientVoiceEnabled = next.ambient_voice_enabled;
  crAmbientWakeWord = next.ambient_voice_wake_word;
  crAmbientStopWord = next.ambient_voice_stop_word;
  crAmbientMinChars = next.ambient_voice_min_chars;
  crAmbientIntervalSec = next.ambient_voice_interval_seconds;
  crAmbientCooldownSec = next.ambient_voice_cooldown_seconds;
  await api('/config', { method: 'PUT', body: JSON.stringify(next) });
  if (!options.silent) toast('环境侦听设置已保存');
  if (options.sync !== false) crAmbientSyncRunning();
}

async function crOnAmbientVoiceToggle() {
  const enabled = !!document.getElementById('setAmbientVoiceEnabled')?.checked;
  crAmbientLastUserToggleAt = Date.now();
  crAmbientSetLocalArmed(enabled);
  try {
    await crSaveAmbientVoiceSettings({ silent: true, sync: false, enabledOverride: enabled });
    if (enabled) {
      await crAmbientSyncRunning({ takeover: true });
      crAmbientUpdateToggleView();
      toast(crAmbientOwned ? `${crAmbientSourceInfo().label}环境侦听已开启` : '环境侦听等待接管');
    } else {
      await crAmbientRelease();
      crAmbientStop(true);
      crAmbientUpdateToggleView();
      toast('环境侦听已关闭');
    }
  } catch (e) {
    crAmbientUpdateToggleView();
    toast('环境侦听保存失败');
  }
}

function crAmbientCanRun() {
  return crAmbientDesired() && crAmbientOwned;
}

async function crAmbientSyncRunning(options = {}) {
  if (_crVoiceRecording || _crVoiceFinishing) return;
  if (!crAmbientVoiceEnabled) {
    crAmbientPausedForTts = false;
    if (crAmbientResumeRetryTimer) { clearTimeout(crAmbientResumeRetryTimer); crAmbientResumeRetryTimer = null; }
    await crAmbientRelease();
    crAmbientStop(true);
    crAmbientUpdateToggleView();
    return;
  }
  if (!crAmbientLocalArmed) {
    crAmbientPausedForTts = false;
    if (crAmbientResumeRetryTimer) { clearTimeout(crAmbientResumeRetryTimer); crAmbientResumeRetryTimer = null; }
    await crAmbientRelease();
    crAmbientStop(false);
    crAmbientSetStatus('本端未开启', 'warn');
    crAmbientUpdateToggleView();
    return;
  }
  if (crPeerDmSelected || !currentRoom || currentRoom.type !== 'group'
      || (typeof crRoomAccess === 'function' && crRoomAccess(currentRoom) !== 'full')) {
    await crAmbientRelease();
    crAmbientStop(false);
    crAmbientSetStatus('切到群聊后生效', 'warn');
    crAmbientUpdateToggleView();
    return;
  }
  if (crAmbientPausedForTts || _ttsEngine?.playing) {
    crAmbientSetStatus('TTS播放中', 'warn');
    return;
  }
  if (!crAmbientOwned) {
    const claimed = await crAmbientClaim(!!options.takeover);
    if (!claimed) return;
  }
  if (!crAmbientIsCapturing()) await crAmbientStart();
}

async function crAmbientStart() {
  if (_crVoiceRecording || _crVoiceFinishing) return;
  if (crAmbientIsCapturing() || !crAmbientCanRun()) return;
  const bridge = crAmbientNativeBridge();
  if (bridge) {
    if (crAmbientStartNative(bridge)) return;
    console.warn('[AmbientVoice] native bridge start failed, falling back to getUserMedia');
  }
  if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === 'undefined') {
    crAmbientSetStatus('浏览器不支持', 'err');
    return;
  }
  try {
    crAmbientStream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
    if (_crVoiceRecording || _crVoiceFinishing || !crAmbientCanRun()) {
      crAmbientStream.getTracks().forEach(track => track.stop());
      crAmbientStream = null;
      return;
    }
    crAmbientAudioCtx = new (window.AudioContext || window.webkitAudioContext)();
    await crAmbientAudioCtx.resume().catch(() => {});
    const source = crAmbientAudioCtx.createMediaStreamSource(crAmbientStream);
    crAmbientAnalyser = crAmbientAudioCtx.createAnalyser();
    crAmbientAnalyser.fftSize = 1024;
    source.connect(crAmbientAnalyser);
    crAmbientNoiseFloor = 0.008;
    crAmbientTranscriptBuffer = [];
    crAmbientUpdateBufferView();
    crAmbientSetStatus('侦听中', 'on');
    crAmbientUpdateToggleView();
    crAmbientMonitor();
  } catch (e) {
    console.warn('[AmbientVoice] start failed:', e);
    crAmbientStop(false);
    crAmbientSetStatus('麦克风失败', 'err');
    toast('无法访问麦克风');
  }
}

function crAmbientStartNative(bridge) {
  crAmbientNativeChunks = [];
  crAmbientNativeSegmentChunks = [];
  crAmbientNativeRecording = false;
  crAmbientUseNative = true;
  crAmbientDiscardSegment = false;
  window._ambientNativeOnChunk = (b64) => crAmbientOnNativeChunk(b64);
  try { if (window.top !== window) window.top._ambientNativeOnChunk = window._ambientNativeOnChunk; } catch(e) {}
  try { if (window.parent !== window) window.parent._ambientNativeOnChunk = window._ambientNativeOnChunk; } catch(e) {}
  const ok = bridge.start();
  if (!ok) {
    crAmbientUseNative = false;
    window._ambientNativeOnChunk = null;
    return false;
  }
  crAmbientNoiseFloor = 0.008;
  crAmbientSpeechFrames = 0;
  crAmbientTranscriptBuffer = [];
  crAmbientUpdateBufferView();
  crAmbientSetStatus('手机侦听中', 'on');
  crAmbientUpdateToggleView();
  return true;
}

function crAmbientNativeLevel(b64) {
  try {
    const bin = atob(b64);
    if (!bin) return 0;
    let sum = 0;
    let count = 0;
    for (let i = 0; i + 1 < bin.length; i += 2) {
      let v = bin.charCodeAt(i) | (bin.charCodeAt(i + 1) << 8);
      if (v & 0x8000) v -= 0x10000;
      const n = v / 32768;
      sum += n * n;
      count++;
    }
    return count ? Math.sqrt(sum / count) : 0;
  } catch(e) {
    return 0;
  }
}

function crAmbientOnNativeChunk(b64) {
  if (!crAmbientUseNative || !crAmbientCanRun() || !b64) return;
  const now = Date.now();
  const level = crAmbientNativeLevel(b64);
  if (!crAmbientNativeRecording) {
    crAmbientNoiseFloor = crAmbientNoiseFloor * 0.96 + Math.min(level, 0.08) * 0.04;
  }
  const threshold = Math.max(0.018, crAmbientNoiseFloor * 3.0);
  const isSpeech = level > threshold;
  if (isSpeech) crAmbientSpeechFrames += 1;
  else crAmbientSpeechFrames = 0;

  if (!crAmbientNativeRecording && !crAmbientEvaluating && crAmbientSpeechFrames >= 3) {
    crAmbientNativeRecording = true;
    crAmbientNativeSegmentChunks = [];
    crAmbientSegmentStartedAt = now;
    crAmbientSilenceStartedAt = 0;
    crAmbientSetStatus('听到人声', 'on');
  }

  if (!crAmbientNativeRecording) return;
  crAmbientNativeSegmentChunks.push(b64);
  if (isSpeech) {
    crAmbientSilenceStartedAt = 0;
  } else if (!crAmbientSilenceStartedAt) {
    crAmbientSilenceStartedAt = now;
  }

  if ((crAmbientSilenceStartedAt && now - crAmbientSilenceStartedAt > 950)
      || now - crAmbientSegmentStartedAt > 16000) {
    crAmbientStopNativeSegment();
  }
}

function crAmbientStopNativeSegment(updateStatus = true) {
  if (!crAmbientNativeRecording) return;
  const duration = (Date.now() - crAmbientSegmentStartedAt) / 1000;
  const chunks = crAmbientNativeSegmentChunks.slice();
  const discard = crAmbientDiscardSegment;
  crAmbientNativeRecording = false;
  crAmbientNativeSegmentChunks = [];
  if (!discard && chunks.length) {
    crAmbientHandleBlob(_crBuildWav(chunks), duration);
  }
  if (updateStatus) crAmbientSetStatus(crAmbientWakePendingUntil > Date.now() ? '即时侦听' : '侦听中', 'on');
}

function crAmbientStop(updateStatus = true) {
  if (crAmbientVadTimer) {
    clearTimeout(crAmbientVadTimer);
    crAmbientVadTimer = null;
  }
  crAmbientDiscardSegment = true;
  if (crAmbientNativeRecording) crAmbientStopNativeSegment(false);
  if (crAmbientUseNative) {
    const bridge = crAmbientNativeBridge();
    if (bridge) try { bridge.stop(); } catch(e) {}
    const nativeHandler = window._ambientNativeOnChunk;
    crAmbientUseNative = false;
    crAmbientNativeChunks = [];
    crAmbientNativeSegmentChunks = [];
    crAmbientNativeRecording = false;
    window._ambientNativeOnChunk = null;
    try { if (window.top !== window && window.top._ambientNativeOnChunk === nativeHandler) window.top._ambientNativeOnChunk = null; } catch(e) {}
    try { if (window.parent !== window && window.parent._ambientNativeOnChunk === nativeHandler) window.parent._ambientNativeOnChunk = null; } catch(e) {}
  }
  if (crAmbientMediaRecorder && crAmbientMediaRecorder.state !== 'inactive') {
    try { crAmbientMediaRecorder.stop(); } catch {}
  }
  crAmbientMediaRecorder = null;
  crAmbientRecording = false;
  crAmbientChunks = [];
  crAmbientTranscriptBuffer = [];
  crAmbientUpdateBufferView();
  crAmbientWakePendingUntil = 0;
  if (crAmbientStream) {
    crAmbientStream.getTracks().forEach(t => t.stop());
    crAmbientStream = null;
  }
  if (crAmbientAudioCtx) {
    crAmbientAudioCtx.close().catch(() => {});
    crAmbientAudioCtx = null;
  }
  crAmbientAnalyser = null;
  if (updateStatus) {
    if (!crAmbientVoiceEnabled) crAmbientSetStatus('关闭', '');
    else if (!crAmbientLocalArmed) crAmbientSetStatus('本端未开启', 'warn');
    else if (crAmbientOwner?.active && crAmbientOwner.client_id !== crAmbientClientId) crAmbientSetStatus(`${crAmbientOwnerLabel()}侦听中`, 'warn');
    else crAmbientSetStatus('待启动', 'warn');
  }
  crAmbientUpdateToggleView();
}

function crAmbientLevel() {
  if (!crAmbientAnalyser) return 0;
  const data = new Uint8Array(crAmbientAnalyser.fftSize);
  crAmbientAnalyser.getByteTimeDomainData(data);
  let sum = 0;
  for (let i = 0; i < data.length; i++) {
    const v = (data[i] - 128) / 128;
    sum += v * v;
  }
  return Math.sqrt(sum / data.length);
}

function crAmbientMonitor() {
  if (!crAmbientStream || !crAmbientAnalyser || !crAmbientCanRun()) return;
  const now = Date.now();
  const level = crAmbientLevel();
  if (!crAmbientRecording) {
    crAmbientNoiseFloor = crAmbientNoiseFloor * 0.96 + Math.min(level, 0.08) * 0.04;
  }
  const threshold = Math.max(0.018, crAmbientNoiseFloor * 3.0);
  const isSpeech = level > threshold;
  if (isSpeech) crAmbientSpeechFrames += 1;
  else crAmbientSpeechFrames = 0;

  if (!crAmbientRecording && crAmbientSpeechFrames >= 3) {
    crAmbientStartSegment();
  }
  if (crAmbientRecording) {
    if (isSpeech) {
      crAmbientSilenceStartedAt = 0;
    } else if (!crAmbientSilenceStartedAt) {
      crAmbientSilenceStartedAt = now;
    }
    if ((crAmbientSilenceStartedAt && now - crAmbientSilenceStartedAt > 950)
        || now - crAmbientSegmentStartedAt > 16000) {
      crAmbientStopSegment();
    }
  }
  crAmbientVadTimer = setTimeout(crAmbientMonitor, 100);
}

function crAmbientStartSegment() {
  if (!crAmbientStream || crAmbientRecording || crAmbientEvaluating) return;
  const mime = _crGetVoiceMime();
  crAmbientChunks = [];
  crAmbientDiscardSegment = false;
  try {
    crAmbientMediaRecorder = new MediaRecorder(crAmbientStream, mime ? { mimeType: mime } : undefined);
    crAmbientMediaRecorder.ondataavailable = e => { if (e.data.size > 0) crAmbientChunks.push(e.data); };
    crAmbientMediaRecorder.onstop = () => {
      const duration = (Date.now() - crAmbientSegmentStartedAt) / 1000;
      const blob = new Blob(crAmbientChunks, { type: crAmbientMediaRecorder?.mimeType || mime || 'audio/webm' });
      const discard = crAmbientDiscardSegment;
      crAmbientChunks = [];
      crAmbientMediaRecorder = null;
      if (!discard) crAmbientHandleBlob(blob, duration);
    };
    crAmbientSegmentStartedAt = Date.now();
    crAmbientSilenceStartedAt = 0;
    crAmbientRecording = true;
    crAmbientMediaRecorder.start(250);
    crAmbientSetStatus('听到人声', 'on');
  } catch (e) {
    console.warn('[AmbientVoice] recorder failed:', e);
    crAmbientRecording = false;
  }
}

function crAmbientStopSegment() {
  if (!crAmbientRecording || !crAmbientMediaRecorder) return;
  crAmbientRecording = false;
  try {
    if (crAmbientMediaRecorder.state !== 'inactive') crAmbientMediaRecorder.stop();
  } catch {}
  crAmbientSetStatus(crAmbientWakePendingUntil > Date.now() ? '即时侦听' : '侦听中', 'on');
}

async function crAmbientHandleBlob(blob, duration) {
  if (!crAmbientCanRun() || duration < 0.55 || !blob || blob.size < 800) return;
  crAmbientSetStatus('识别中', 'on');
  const text = await crAmbientTranscribe(blob);
  if (!crAmbientCanRun()) return;
  if (!text) {
    crAmbientSetStatus('侦听中', 'on');
    return;
  }
  await crAmbientHandleTranscript(text);
}

async function crAmbientTranscribe(blob) {
  const ext = blob.type.includes('wav') ? 'wav' : (blob.type.includes('mp4') ? 'mp4' : 'webm');
  for (let i = 0; i < 2; i++) {
    try {
      const fd = new FormData();
      fd.append('file', blob, `ambient.${ext}`);
      const resp = await fetch('/api/voice/transcribe', { method: 'POST', body: fd });
      const data = await resp.json();
      const text = (data.text || '').trim();
      if (text) return text;
    } catch (e) {
      console.warn(`[AmbientVoice] ASR attempt ${i + 1} failed:`, e);
    }
  }
  return '';
}

function crAmbientTextHasPhrase(text, phrase) {
  const wake = (phrase || '').trim();
  if (!wake) return false;
  const compactText = text.replace(/\s+/g, '');
  const compactWake = wake.replace(/\s+/g, '');
  return text.includes(wake) || (compactWake && compactText.includes(compactWake));
}

function crAmbientTextHasWakeWord(text) {
  return crAmbientTextHasPhrase(text, crAmbientWakeWord);
}

function crAmbientTextHasStopWord(text) {
  return crAmbientTextHasPhrase(text, crAmbientStopWord);
}

function crAmbientRemoveWakeWord(text) {
  const wake = (crAmbientWakeWord || '').trim();
  if (!wake) return text.trim();
  return text.replaceAll(wake, '').replace(/\s+/g, ' ').trim();
}

async function crAmbientHandleTranscript(text) {
  const cleaned = text.replace(/\s+/g, ' ').trim();
  if (!cleaned || !crAmbientCanRun()) return;
  if (crAmbientTextHasStopWord(cleaned)) {
    const wasPending = crAmbientWakePendingUntil > Date.now();
    crAmbientWakePendingUntil = 0;
    crAmbientTranscriptBuffer = [];
    crAmbientUpdateBufferView();
    crAmbientSetStatus(wasPending ? '即时已结束' : '侦听中', wasPending ? 'warn' : 'on');
    if (wasPending) {
      toast('即时侦听已结束');
      setTimeout(() => { if (crAmbientCanRun()) crAmbientSetStatus('侦听中', 'on'); }, 1800);
    }
    return;
  }
  if (crAmbientTextHasWakeWord(cleaned)) {
    const rest = crAmbientRemoveWakeWord(cleaned);
    crAmbientTranscriptBuffer = [];
    crAmbientUpdateBufferView();
    if (rest.length >= 4) {
      await crAmbientEvaluate(rest, true);
    } else {
      crAmbientWakePendingUntil = Date.now() + 20000;
      crAmbientSetStatus('即时侦听', 'warn');
    }
    return;
  }
  if (crAmbientWakePendingUntil > Date.now()) {
    crAmbientWakePendingUntil = 0;
    await crAmbientEvaluate(cleaned, true);
    return;
  }

  crAmbientTranscriptBuffer.push(cleaned);
  while (crAmbientTranscriptBuffer.join('').length > 2200) crAmbientTranscriptBuffer.shift();
  crAmbientUpdateBufferView();
  const total = crAmbientTranscriptBuffer.join('').length;
  const dueByChars = total >= crAmbientMinChars;
  const dueByTime = total >= 80 && Date.now() - crAmbientLastCheckAt >= crAmbientIntervalSec * 1000;
  crAmbientSetStatus(`累计 ${total}`, 'on');
  if (dueByChars || dueByTime) {
    const transcript = crAmbientTranscriptBuffer.join('\n');
    crAmbientTranscriptBuffer = [];
    crAmbientUpdateBufferView();
    await crAmbientEvaluate(transcript, false);
  }
}

async function crAmbientEvaluate(transcript, forced) {
  if (crPeerDmSelected || !currentRoom || currentRoom.type !== 'group'
      || (typeof crRoomAccess === 'function' && crRoomAccess(currentRoom) !== 'full')
      || crAmbientEvaluating) return;
  if (!crAmbientOwned) {
    crAmbientSetStatus('等待接管', 'warn');
    return;
  }
  crAmbientEvaluating = true;
  crAmbientLastCheckAt = Date.now();
  crAmbientSetStatus(forced ? '唤醒中' : '筛选中', forced ? 'warn' : 'on');
  const src = crAmbientSourceInfo();
  try {
    const resp = await fetch(`${API}/rooms/${currentRoom.id}/ambient-voice/evaluate`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        transcript,
        forced,
        listener_client_id: crAmbientClientId,
        listener_source: src.source,
        listener_label: src.label,
        model: chatroomModel,
        connor_model: chatroomConnorModel,
        tts_enabled: crTtsEnabled,
        tts_aion_voice: crTtsAionVoice,
        tts_connor_voice: crTtsConnorVoice,
      }),
    });
    const result = await resp.json();
    if (result.debug) crHandleDebug(result.debug);
    if (result.triggered) {
      const speakerName = crName(result.speaker);
      crAmbientSetStatus(`${speakerName} 已唤醒`, 'warn');
      toast(`${speakerName} 听见了，正在插话`);
      setTimeout(() => { if (crAmbientCanRun()) crAmbientSetStatus('侦听中', 'on'); }, 2500);
    } else if (result.skipped === 'cooldown') {
      crAmbientSetStatus(`冷却 ${result.cooldown_remaining || ''}s`, 'warn');
    } else if (result.skipped === 'listener_lost' || result.skipped === 'listener_required' || result.skipped === 'listener_expired') {
      crAmbientApplyListenerState(result.listener || null);
    } else {
      crAmbientSetStatus(crAmbientCanRun() ? '侦听中' : '待启动', crAmbientCanRun() ? 'on' : 'warn');
    }
  } catch (e) {
    console.warn('[AmbientVoice] evaluate failed:', e);
    crAmbientSetStatus('筛选失败', 'err');
  } finally {
    crAmbientEvaluating = false;
  }
}

window.addEventListener('beforeunload', () => {
  if (crAmbientOwned) {
    try {
      const body = JSON.stringify({ client_id: crAmbientClientId });
      navigator.sendBeacon?.(`${API}/ambient-voice/release`, new Blob([body], { type: 'application/json' }));
    } catch(e) {}
  }
  crAmbientStop(false);
});

function crHandleDebug(data) {
  const d = data?.data && data.data.type === 'debug' ? data.data : data;
  if (!d || d.type !== 'debug') return;
  if (!currentRoom || d.room_id !== currentRoom.id) return;
  if (d.msg_id) crMsgDebugData[d.msg_id] = d;
  crAddSystemLog(d);
}

const CR_SYS_LOG_READ_ERRORS_KEY = 'aion_cr_system_log_read_errors_v1';
let _crSysLogReadErrorKeys = null;

function _crSystemLogErrorKey(d) {
  if (!d || typeof d !== 'object') return '';
  const room = d.room_id || currentRoom?.id || '';
  const key = d.log_id || d.usage?.system_log_id || d._id || (d.msg_id ? `msg:${d.msg_id}` : '');
  return key ? `${room}:${key}` : '';
}

function _crGetReadErrorKeys() {
  if (_crSysLogReadErrorKeys) return _crSysLogReadErrorKeys;
  _crSysLogReadErrorKeys = new Set();
  try {
    if (typeof localStorage !== 'undefined') {
      const saved = JSON.parse(localStorage.getItem(CR_SYS_LOG_READ_ERRORS_KEY) || '[]');
      if (Array.isArray(saved)) {
        for (const key of saved) {
          if (typeof key === 'string' && key) _crSysLogReadErrorKeys.add(key);
        }
      }
    }
  } catch (_) {}
  return _crSysLogReadErrorKeys;
}

function _crIsErrorRead(d) {
  const key = _crSystemLogErrorKey(d);
  return !!key && _crGetReadErrorKeys().has(key);
}

function _crMarkErrorsRead(entries) {
  const readSet = _crGetReadErrorKeys();
  let changed = false;
  for (const d of entries || []) {
    if (!d?.has_error) continue;
    const key = _crSystemLogErrorKey(d);
    if (!key) continue;
    if (readSet.has(key)) {
      readSet.delete(key);
      readSet.add(key);
    } else {
      readSet.add(key);
      changed = true;
    }
  }
  if (changed) {
    try {
      if (typeof localStorage !== 'undefined') {
        const keys = [...readSet].slice(-300);
        _crSysLogReadErrorKeys = new Set(keys);
        localStorage.setItem(CR_SYS_LOG_READ_ERRORS_KEY, JSON.stringify(keys));
      }
    } catch (_) {}
  }
}

function _crMergeToolExecutions(existingList, incomingList) {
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

function crAddSystemLog(d, live = true) {
  if (!currentRoom || d?.room_id !== currentRoom.id) return;
  const id = d.log_id || d.usage?.system_log_id;
  const index = crSystemLogs.findIndex(item => id ? item.log_id === id
    : !item.log_id && d.msg_id && item.msg_id === d.msg_id);
  const previous = crSystemLogs[index] || {};
  if (previous.finished_at && d.status === 'running') return;
  if (previous.prompt_source === 'dispatch' && d.status === 'running' && d.prompt_source !== 'dispatch') return;
  if (!live && previous.type === 'debug' && d.type !== 'debug') return;
  const started = d.started_at ?? previous.started_at ?? Date.now()/1000;
  const runtimeInfo = (previous.runtime_info || d.runtime_info)
    ? { ...(previous.runtime_info || {}), ...(d.runtime_info || {}) }
    : (d.runtime_info ?? previous.runtime_info);
  const generationParams = (previous.generation_params || d.generation_params)
    ? { ...(previous.generation_params || {}), ...(d.generation_params || {}) }
    : (d.generation_params ?? previous.generation_params);
  const toolExecutions = _crMergeToolExecutions(previous.tool_executions, d.tool_executions);
  const item = {...previous,...d,log_id:id,started_at:started,
    model_key: d.model_key || previous.model_key,
    ...(runtimeInfo !== undefined ? { runtime_info: runtimeInfo } : {}),
    ...(generationParams !== undefined ? { generation_params: generationParams } : {}),
    ...(toolExecutions.length ? { tool_executions: toolExecutions } : {}),
    _ts:new Date(started*1000).toLocaleTimeString('zh-CN',{hour12:false}),
    _id:previous._id || 'cr_slog_'+(id || Math.random().toString(36).slice(2))};
  if (index >= 0) crSystemLogs.splice(index,1);
  crSystemLogs.unshift(item);
  crSystemLogs.sort((a,b) => b.started_at-a.started_at);
  crSystemLogs = crSystemLogs.slice(0,100);
  const modalOpen = !!document.getElementById('crSysLogModal')?.classList?.contains('show');
  if (item.has_error && modalOpen) {
    _crMarkErrorsRead([item]);
  }
  if (live && item.has_error && !modalOpen && !_crIsErrorRead(item)) {
    crSysLogHasUnreadError = true;
    document.getElementById('crSysLogBtn')?.classList?.add('cr-syslog-btn-flash');
  }
  if (live && modalOpen) crRenderSystemLogList();
}

function crLogTitle(d) {
  return [d.actor && crName(d.actor), d.model || (d.log_kind === 'ambient_voice' ? 'ambient-sentinel' : '?')].filter(Boolean).join(' · ');
}

function crSystemLogStatus(status) {
  return { running: '调用中', success: '成功', error: '失败', cancelled: '已中断' }[status] || status;
}

function crPromptLabel(d) {
  return d.prompt_source === 'dispatch' ? '实际发送的 Prompt' : '请求记录中的 Prompt';
}

function crFixed(value, digits = 4) {
  const n = Number(value);
  return Number.isFinite(n) ? n.toFixed(digits) : (0).toFixed(digits);
}

function _crExtractKiroCredits(entry) {
  const v = entry?.runtime_info?.environment?.kiro_credits;
  return typeof v === 'number' && Number.isFinite(v) && v >= 0 ? v : null;
}

function _crFormatKiroCredits(value) {
  return String(Number(value.toFixed(3)));
}

function crBuildTokenHtml(u, entry) {
  if (u?.protocol === 'anthropic_messages') return esc(SysLogFilter.anthropicUsage(u));
  const credits = _crExtractKiroCredits(entry);
  const creditHtml = credits !== null
    ? `💳 <span class="tok-label">积分:</span><span class="tok-value">${_crFormatKiroCredits(credits)}</span>`
    : '';
  if (!u) return creditHtml || '🔤 token 无数据';
  const raw = u.raw;
  const parts = [];
  if (raw) {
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
    } else if (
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
      if (reasoning) parts.push(`<span class="tok-label">推理:</span><span class="tok-value tok-thinking">${reasoning}</span>`);
      parts.push(`<span class="tok-label">总计:</span><span class="tok-value">${raw.total_tokens || u.total_tokens || input + output}</span>`);
    }
  }
  if (parts.length === 0) {
    parts.push(`<span class="tok-label">输入:</span><span class="tok-value">${u.prompt_tokens || 0}</span>`);
    parts.push(`<span class="tok-label">输出:</span><span class="tok-value">${u.completion_tokens || 0}</span>`);
    parts.push(`<span class="tok-label">总计:</span><span class="tok-value">${u.total_tokens || 0}</span>`);
  }
  return '🔤 ' + parts.join(' ') + (creditHtml ? ` · ${creditHtml}` : '');
}

function crBuildTokenDetailHtml(u) {
  if (u?.protocol === 'anthropic_messages') return '<pre>' + esc(SysLogFilter.anthropicUsage(u, true)) + '</pre>';
  if (!u || !u.raw) return '';
  let html = '<h4>🔤 Token 用量详情（服务器原始数据）</h4><div class="cr-syslog-token-raw">';
  for (const [k, v] of Object.entries(u.raw)) {
    if (v === null || v === undefined) continue;
    const val = typeof v === 'object' ? JSON.stringify(v) : String(v);
    html += `<div><span class="tok-label">${esc(k)}:</span> <span class="tok-value">${esc(val)}</span></div>`;
  }
  html += '</div>';
  return html;
}

function _crSysEsc(v) {
  const s = v === null || v === undefined ? '' : String(v);
  return typeof esc === 'function' ? esc(s) : s;
}

function _crSysJson(v) {
  if (v === null || v === undefined) return '';
  if (typeof v === 'string') return v;
  try { return JSON.stringify(v, null, 2); } catch (_) { return String(v); }
}

function _crParamStatusLabel(status) {
  return ({ sent: '已发送', not_sent: '未发送', unsupported: '不支持', unavailable: '无法获取' })[status] || status || '未知';
}

function _crToolMechanismLabel(mech) {
  return ({
    tool_calls: '标准 tool_calls',
    mcp: 'MCP 工具',
    text_command: '文字协议指令',
    cli_native: 'CLI 原生工具',
  })[mech] || mech || '未知机制';
}

function crBuildRuntimeInfoSectionHtml(info) {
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
    rows.push(['运行环境', _crSysJson(info.environment)]);
  }
  const rowsHtml = rows.map(([k, v]) =>
    `<div class="syslog-kv-row"><span class="syslog-kv-k">${_crSysEsc(k)}</span><span class="syslog-kv-v">${_crSysEsc(v)}</span></div>`
  ).join('');
  return `<details class="syslog-section"><summary class="syslog-section-summary">🖥️ 模型运行信息 · ${_crSysEsc(provider)} / ${_crSysEsc(modelId)} · 版本: ${_crSysEsc(ver)}</summary><div class="syslog-section-body syslog-kv-grid">${rowsHtml}</div></details>`;
}

function crBuildGenerationParamsSectionHtml(gp) {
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
      : _crParamStatusLabel(st);
    const extra = [meta?.wire_key ? `字段:${meta.wire_key}` : '', meta?.note || ''].filter(Boolean).join(' · ');
    return `<div class="syslog-kv-row"><span class="syslog-kv-k">${_crSysEsc(k)}</span><span class="syslog-kv-v"><span class="syslog-param-badge st-${_crSysEsc(st)}">${_crSysEsc(_crParamStatusLabel(st))}</span> ${st === 'sent' ? _crSysEsc(valStr) : ''}${extra ? ` <span class="syslog-note">(${_crSysEsc(extra)})</span>` : ''}</span></div>`;
  }).join('');
  return `<details class="syslog-section"><summary class="syslog-section-summary">⚙️ 模型生成参数 · ${_crSysEsc(summaryText)}</summary><div class="syslog-section-body syslog-kv-grid">${rowsHtml}</div></details>`;
}

function crBuildToolExecutionsSectionHtml(list) {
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
      blocks.push(`<div class="syslog-tool-block"><div class="syslog-tool-lbl">模型原始输出指令</div><pre class="syslog-tool-pre">${_crSysEsc(t.raw_command)}</pre></div>`);
    }
    const actionLine = [t?.parsed_action ? `action=${t.parsed_action}` : '', t?.arguments !== undefined && t?.arguments !== null ? _crSysJson(t.arguments) : ''].filter(Boolean).join('\n');
    if (actionLine) {
      const truncArg = t?.arguments_truncated ? `<span class="syslog-trunc-badge">已截断 · 原长 ${t.arguments_original_chars || '?'} 字符</span>` : '';
      blocks.push(`<div class="syslog-tool-block"><div class="syslog-tool-lbl">后端解析操作与参数 ${truncArg}</div><pre class="syslog-tool-pre">${_crSysEsc(actionLine)}</pre></div>`);
    }
    if (t?.result !== undefined && t?.result !== null && t?.result !== '') {
      const truncRes = t?.result_truncated ? `<span class="syslog-trunc-badge">已截断 · 原长 ${t.result_original_chars || '?'} 字符</span>` : '';
      blocks.push(`<div class="syslog-tool-block"><div class="syslog-tool-lbl">实际执行结果 ${truncRes}</div><pre class="syslog-tool-pre">${_crSysEsc(_crSysJson(t.result))}</pre></div>`);
    }
    if (t?.error) {
      const truncErr = t?.error_truncated ? `<span class="syslog-trunc-badge">已截断 · 原长 ${t.error_original_chars || '?'} 字符</span>` : '';
      blocks.push(`<div class="syslog-tool-block error"><div class="syslog-tool-lbl">错误信息 ${truncErr}</div><pre class="syslog-tool-pre">${_crSysEsc(t.error)}</pre></div>`);
    }
    return `<div class="syslog-tool-card st-${_crSysEsc(st)}"><div class="syslog-tool-head"><span class="syslog-tool-seq">${_crSysEsc(seq)}</span><span class="syslog-tool-mech">${_crSysEsc(_crToolMechanismLabel(t?.mechanism))}</span><span class="syslog-tool-name">${_crSysEsc(t?.tool_name || '?')}</span><span class="syslog-tool-st st-${_crSysEsc(st)}">${stLabel}</span><span class="syslog-tool-dur">${_crSysEsc(dur)}</span></div>${linkParts ? `<div class="syslog-tool-meta">${_crSysEsc(linkParts)}</div>` : ''}${blocks.join('')}</div>`;
  }).join('');
  return `<details class="syslog-section"><summary class="syslog-section-summary">🛠️ 工具执行记录 · ${list.length} 次（${summaryStats}）</summary><div class="syslog-section-body syslog-tool-list">${cardsHtml}</div></details>`;
}

function crFormatRuntimeInfoForCopy(info, lines) {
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

function crFormatGenerationParamsForCopy(gp, lines) {
  if (!gp || typeof gp !== 'object') return;
  const fields = gp.fields && typeof gp.fields === 'object' ? gp.fields : {};
  const itemLines = Object.entries(fields).map(([k, meta]) => {
    const st = (meta && meta.status) || 'unavailable';
    const val = st === 'sent' ? JSON.stringify(meta.value) : _crParamStatusLabel(st);
    return `  ${k}: [${st}] ${val}${meta?.note ? ` (${meta.note})` : ''}`;
  });
  if (gp.actual_sent && Object.keys(gp.actual_sent).length) {
    itemLines.push(`  actual_sent: ${JSON.stringify(gp.actual_sent)}`);
  }
  if (itemLines.length) lines.push('模型生成参数:\n' + itemLines.join('\n'));
}

function crFormatToolExecutionsForCopy(list, lines) {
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

function crBuildRedactionSectionHtml(d) {
  const info = d && d.redaction_info && typeof d.redaction_info === 'object' ? d.redaction_info : null;
  if (!d || (!d.redacted && !(info && info.count > 0))) return '';
  const count = (info && info.count) || 0;
  const rules = Array.isArray(info?.rules) && info.rules.length ? info.rules.join('、') : 'unknown';
  const fields = Array.isArray(info?.fields) && info.fields.length ? info.fields.join('、') : 'unknown';
  return `<details class="syslog-section"><summary class="syslog-section-summary">🔒 敏感信息已脱敏（${count} 处）</summary><div class="syslog-section-body syslog-kv-grid"><div class="syslog-kv-row"><span class="syslog-kv-k">脱敏命中规则</span><span class="syslog-kv-v">${_crSysEsc(rules)}</span></div><div class="syslog-kv-row"><span class="syslog-kv-k">脱敏字段</span><span class="syslog-kv-v">${_crSysEsc(fields)}</span></div></div></details>`;
}

function crBuildReasoningSectionHtml(reasoning) {
  if (!reasoning || typeof reasoning !== 'string') return '';
  return `<details class="syslog-section"><summary class="syslog-section-summary">💭 思考 / 推理过程（${reasoning.length} 字符）</summary><div class="syslog-section-body"><pre class="syslog-tool-pre">${_crSysEsc(reasoning)}</pre></div></details>`;
}

function crBuildOutputSectionHtml(d) {
  if (!d || typeof d !== 'object') return '';
  const rawOut = typeof d.output_text === 'string' ? d.output_text : '';
  const finalOut = typeof d.final_output === 'string' ? d.final_output : '';
  const hasOutData = d.output_data !== undefined && d.output_data !== null && d.output_data !== '';
  if (!rawOut && !finalOut && !hasOutData) return '';
  const blocks = [];
  if (rawOut) {
    blocks.push(`<div class="syslog-tool-block"><div class="syslog-tool-lbl">模型原始输出 (${rawOut.length} 字符)</div><pre class="syslog-tool-pre">${_crSysEsc(rawOut)}</pre></div>`);
  }
  if (finalOut && finalOut !== rawOut) {
    blocks.push(`<div class="syslog-tool-block"><div class="syslog-tool-lbl">最终呈现输出 (${finalOut.length} 字符)</div><pre class="syslog-tool-pre">${_crSysEsc(finalOut)}</pre></div>`);
  }
  if (hasOutData) {
    const dataStr = _crSysJson(d.output_data);
    if (dataStr && dataStr !== rawOut && dataStr !== finalOut) {
      blocks.push(`<div class="syslog-tool-block"><div class="syslog-tool-lbl">结构化输出数据</div><pre class="syslog-tool-pre">${_crSysEsc(dataStr)}</pre></div>`);
    }
  }
  if (!blocks.length) return '';
  const primaryLen = (finalOut || rawOut || '').length;
  const badge = primaryLen ? `（${primaryLen} 字符）` : '';
  return `<details class="syslog-section"><summary class="syslog-section-summary">📤 模型最终输出${badge}</summary><div class="syslog-section-body">${blocks.join('')}</div></details>`;
}

function crBuildSystemLogDetailHtml(d) {
  if (!d || typeof d !== 'object') return '';
  const isError = !!d.has_error;
  const mems = Array.isArray(d.recalled_memories) ? d.recalled_memories : [];
  let detailHtml = '';

  if (isError && d.error_text) {
    detailHtml += `<div style="color:#f44336;margin-bottom:8px;word-break:break-all;">⚠️ ${esc(d.error_text)}</div>`;
  }
  if (d.log_kind === 'ambient_voice') {
    if (d.ambient_source) detailHtml += `<div class="debug-recall-keywords">🎙️ 音源: ${esc(d.ambient_source)}</div>`;
    if (d.ambient_topic) detailHtml += `<div class="debug-recall-keywords">📌 话题: ${esc(d.ambient_topic)}</div>`;
    if (d.ambient_reason) detailHtml += `<div class="debug-recall-keywords">💬 原因: ${esc(d.ambient_reason)}</div>`;
    if (d.ambient_summary) detailHtml += `<div class="debug-recall-query">${esc(d.ambient_summary)}</div>`;
  }
  detailHtml += crBuildTokenDetailHtml(d.usage);
  detailHtml += crBuildRuntimeInfoSectionHtml(d.runtime_info);
  detailHtml += crBuildGenerationParamsSectionHtml(d.generation_params);
  detailHtml += crBuildToolExecutionsSectionHtml(d.tool_executions);
  detailHtml += crBuildRedactionSectionHtml(d);
  if (d.is_search_needed !== undefined) {
    const searchTag = d.is_search_needed ? '<span style="color:#4caf50">✅ 需要搜索</span>' : '<span style="color:#ff9800">⏭️ 无需搜索</span>';
    detailHtml += `<div class="debug-recall-keywords">前置哨兵判断: ${searchTag}</div>`;
  }
  if (d.recall_topic) {
    detailHtml += `<div class="debug-recall-keywords">📌 话题: <span style="color:#4fc3f7">${esc(d.recall_topic)}</span></div>`;
  }
  if (d.recall_keywords) {
    detailHtml += `<div class="debug-recall-keywords">🏷️ 关键词: ${esc(d.recall_keywords)}</div>`;
  }
  if (d.recall_query) {
    detailHtml += `<h4>🔍 向量匹配查询</h4><div class="debug-recall-query">${esc(d.recall_query)}</div>`;
  }
  const top6 = Array.isArray(d.debug_top6) ? d.debug_top6 : [];
  if (!d.recall_verdict && top6.length) {
    const topItems = top6.map(m => {
      const score = Number(m.score || 0);
      const passed = score >= 0.45;
      return `<div class="debug-mem-item ${passed ? '' : 'below-threshold'}"><span class="score">${crFixed(score)}</span><span class="score-detail">vec:${crFixed(m.vec_sim, 3)} kw:${crFixed(m.kw_score, 3)} imp:${crFixed(m.importance, 2)}</span><span class="content">${esc(m.content || '')}</span>${!passed ? '<span class="threshold-tag">未达标</span>' : ''}</div>`;
    }).join('');
    detailHtml += `<h4>📊 记忆库 Top6 得分 (阈值 0.45)</h4>${topItems}`;
  }
  if (!d.recall_verdict && mems.length) {
    const envObj = d?.runtime_info?.environment;
    const hasFilterOrBackfill = !!(
      envObj && ((Number(envObj.deduped_recalled_count || 0) > 0) || (Number(envObj.backfilled_recalled_count || 0) > 0))
    );
    const recalledHeading = hasFilterOrBackfill
      ? `🧠 召回候选 (${mems.length} 条)`
      : `🧠 实际召回记忆 (${mems.length} 条)`;
    const memItems = mems.map(m => `<div class="debug-mem-item"><span class="score">${crFixed(m.score)}</span><span class="type">${esc(m.type || '')}</span><span class="content">${esc(m.content || '')}</span></div>`).join('');
    detailHtml += `<h4>${recalledHeading}</h4>${memItems}`;
  }
  if (d.recall_verdict) detailHtml += RecallVerdict.html(d.recall_verdict);
  detailHtml += crBuildCarriedMemoriesSectionHtml(d);
  const prompts = Array.isArray(d.prompt_messages) ? d.prompt_messages : [];
  if (prompts.length) {
    const pmItems = prompts.map(m => {
      const roleCls = m.role === 'user' ? 'user' : 'assistant';
      return `<div class="debug-prompt-item"><span class="debug-prompt-role ${roleCls}">[${esc(m.role || '')}]</span> <span class="debug-prompt-text">${esc(m.content || '')}</span></div>`;
    }).join('');
    detailHtml += `<h4>📝 ${crPromptLabel(d)} (${d.prompt_count || prompts.length} 条)</h4><div class="debug-prompt-list">${pmItems}</div>`;
  }
  detailHtml += crBuildReasoningSectionHtml(d.reasoning_content);
  detailHtml += crBuildOutputSectionHtml(d);
  return detailHtml;
}

function crFormatSystemLogForCopy(d) {
  const lines = [];
  lines.push(`[${d._ts || ''}] ${crLogTitle(d)}`);
  if (d.conv_id) lines.push(`对话 ID: ${d.conv_id}`);
  if (d.room_id) lines.push(`聊天室 ID: ${d.room_id}`);
  if (d.source) lines.push(`来源: ${d.source}`);
  if (d.status) lines.push(`状态: ${crSystemLogStatus(d.status)}`);
  if (d.duration_seconds != null) lines.push(`耗时: ${d.duration_seconds} 秒`);
  crFormatRuntimeInfoForCopy(d.runtime_info, lines);
  crFormatGenerationParamsForCopy(d.generation_params, lines);
  crFormatToolExecutionsForCopy(d.tool_executions, lines);
  if (d.redacted || (d.redaction_info && d.redaction_info.count)) {
    const info = d.redaction_info || {};
    lines.push(`脱敏标记: 已脱敏 ${info.count || 0} 处 | 规则: ${(info.rules || []).join(', ') || 'unknown'} | 字段: ${(info.fields || []).join(', ') || 'unknown'}`);
  }
  if (d.usage) lines.push(`Token 用量: ${JSON.stringify(d.usage)}`);
  const creditsForCopy = _crExtractKiroCredits(d);
  if (creditsForCopy !== null) lines.push(`Kiro 积分: ${_crFormatKiroCredits(creditsForCopy)}`);
  if (d.has_error && d.error_text) lines.push(`错误: ${d.error_text}`);
  if (d.log_kind === 'ambient_voice') {
    if (d.ambient_source) lines.push(`音源: ${d.ambient_source}`);
    if (d.ambient_topic) lines.push(`话题: ${d.ambient_topic}`);
    if (d.ambient_reason) lines.push(`原因: ${d.ambient_reason}`);
    if (d.ambient_summary) lines.push(`去噪摘要:\n${d.ambient_summary}`);
  }
  if (d.recall_topic) lines.push(`话题: ${d.recall_topic}`);
  if (d.recall_keywords) lines.push(`关键词: ${d.recall_keywords}`);
  if (d.recall_query) lines.push(`向量匹配查询:\n${d.recall_query}`);
  if (!d.recall_verdict && Array.isArray(d.debug_top6) && d.debug_top6.length) {
    lines.push('记忆库 Top6:');
    d.debug_top6.forEach((m, i) => {
      lines.push(`${i + 1}. score=${m.score} vec=${m.vec_sim} kw=${m.kw_score} imp=${m.importance}\n${m.content || ''}`);
    });
  }
  if (d.recall_verdict) lines.push(RecallVerdict.copy(d.recall_verdict));
  const envForCopy = d?.runtime_info?.environment;
  const dedupCntCopy = Number(envForCopy?.deduped_recalled_count || 0) || 0;
  const backfillCntCopy = Number(envForCopy?.backfilled_recalled_count || 0) || 0;
  if (!d.recall_verdict && Array.isArray(d.recalled_memories) && d.recalled_memories.length) {
    lines.push((dedupCntCopy > 0 || backfillCntCopy > 0) ? '召回候选记忆:' : '实际召回记忆:');
    d.recalled_memories.forEach((m, i) => {
      lines.push(`${i + 1}. score=${m.score} type=${m.type || ''}\n${m.content || ''}`);
    });
  }
  const sentForCopy = Array.isArray(envForCopy?.sent_recalled_memories) ? envForCopy.sent_recalled_memories : [];
  if (!d.recall_verdict && (dedupCntCopy > 0 || backfillCntCopy > 0) && sentForCopy.length) {
    lines.push('本次实际发送记忆(含补位):\n' + sentForCopy.map((m, i) => `${i + 1}. ${m.backfilled ? '[补位] ' : ''}${m.content || ''}`).join('\n'));
  }
  const carriedForCopy = Array.isArray(envForCopy?.carried_memories) ? envForCopy.carried_memories : [];
  if (carriedForCopy.length) {
    lines.push('热会话沿用记忆:\n' + carriedForCopy.map((m, i) => `${i + 1}. [第 #${m.turn || '?'} 轮] ${m.content || ''}`).join('\n'));
  }
  if (Array.isArray(d.prompt_messages) && d.prompt_messages.length) {
    lines.push(crPromptLabel(d));
    d.prompt_messages.forEach((m, i) => {
      lines.push(`--- ${i + 1}. ${m.role || ''} ---\n${m.content || ''}`);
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
    const dataText = _crSysJson(d.output_data);
    if (dataText && dataText !== d.output_text && dataText !== d.final_output) {
      lines.push(`结构化输出数据:\n${dataText}`);
    }
  }
  return lines.join('\n\n');
}

async function crCopySystemLogEntry(id) {
  const item = crSystemLogs.find(log => log._id === id);
  if (!item) return;
  try {
    await navigator.clipboard.writeText(crFormatSystemLogForCopy(item));
    toast('已复制本条系统日志全文');
  } catch (e) {
    console.error('复制聊天室系统日志失败:', e);
    toast('复制失败');
  }
}

var crSysLogFilter = 'all';

function _crGetSysLogFilterApi() {
  return typeof SysLogFilter !== 'undefined' ? SysLogFilter : null;
}

function crGetFilteredSystemLogs() {
  const api = _crGetSysLogFilterApi();
  return api ? api.filterLogs(crSystemLogs, crSysLogFilter) : crSystemLogs;
}

function crRenderSystemLogFilters() {
  const filtersEl = document.getElementById('crSysLogFilters');
  const api = _crGetSysLogFilterApi();
  crSysLogFilter = api ? api.normalizeFilter(crSysLogFilter) : 'all';
  if (filtersEl && api) {
    filtersEl.innerHTML = api.renderFilterBarHtml(crSystemLogs, crSysLogFilter, {
      handlerName: 'crSetSystemLogFilter',
      buttonClass: 'cr-syslog-filter-btn',
      activeClass: 'active',
      zeroClass: 'is-zero',
      errorClass: 'is-error',
      badgeClass: 'cr-syslog-filter-count',
    });
  }
  const copyAllBtn = document.getElementById('crSysLogCopyAllBtn');
  if (copyAllBtn && api) {
    const filteredCount = api.filterLogs(crSystemLogs, crSysLogFilter).length;
    copyAllBtn.textContent = crSysLogFilter === 'all' ? '复制全部' : `复制当前 (${filteredCount})`;
  }
}

function crSetSystemLogFilter(filterId) {
  const api = _crGetSysLogFilterApi();
  crSysLogFilter = api ? api.normalizeFilter(filterId) : 'all';
  crRenderSystemLogList();
}

async function crCopyAllSystemLogs() {
  const targets = crGetFilteredSystemLogs();
  if (!targets.length) return;
  try {
    await navigator.clipboard.writeText(targets.map(crFormatSystemLogForCopy).join('\n\n==============================\n\n'));
    toast(crSysLogFilter === 'all' ? '已复制全部系统日志' : '已复制当前筛选的系统日志');
  } catch (e) {
    console.error('复制全部聊天室系统日志失败:', e);
    toast('复制失败');
  }
}

function crAmbientSkipLabel(reason) {
  return ({
    sentinel_rejected: '哨兵未放行',
    cooldown: '冷却中',
    already_generating: '已有插话生成中',
    not_group_room: '不在群聊',
    disabled: '环境侦听关闭',
    too_short: '内容过短',
  })[reason] || reason || '';
}

function crBuildAmbientLogEntry(d, detailId) {
  const filterApi = _crGetSysLogFilterApi();
  const muted = filterApi && typeof filterApi.isMutedError === 'function' && filterApi.isMutedError(d);
  const skipped = d.ambient_skipped || '';
  const status = d.ambient_should_wake ? '已唤醒' : (skipped ? crAmbientSkipLabel(skipped) : '未唤醒');
  const statusCls = d.ambient_should_wake ? 'wake' : (skipped === 'sentinel_rejected' ? 'reject' : 'skip');
  const speaker = d.ambient_speaker ? `，唤醒 ${esc(crName(d.ambient_speaker))}` : '';
  const topic = d.ambient_topic ? `，话题：${esc(d.ambient_topic)}` : '';
  const reason = d.ambient_reason || skipped || '';
  let detailHtml = '';
  if (d.has_error && d.error_text) {
    detailHtml += `<div style="color:#f44336;margin-bottom:8px;word-break:break-all;">${esc(d.error_text)}</div>`;
  }
  detailHtml += `<div class="debug-recall-keywords">模式: ${d.ambient_forced ? '即时唤醒（不经过哨兵）' : '普通环境哨兵'}</div>`;
  if (d.ambient_source) detailHtml += `<div class="debug-recall-keywords">音源: ${esc(d.ambient_source)}</div>`;
  detailHtml += `<div class="debug-recall-keywords">判定: <span class="ambient-log-status ${statusCls}">${esc(status)}</span>${speaker}</div>`;
  if (reason) detailHtml += `<div class="debug-recall-keywords">原因: ${esc(reason)}</div>`;
  if (d.ambient_topic) detailHtml += `<div class="debug-recall-keywords">话题: <span style="color:#4fc3f7">${esc(d.ambient_topic)}</span></div>`;
  if (d.ambient_importance !== undefined) detailHtml += `<div class="debug-recall-keywords">重要度: ${crFixed(d.ambient_importance, 2)}</div>`;
  if (d.ambient_summary) detailHtml += `<h4>去噪摘要</h4><div class="debug-recall-query">${esc(d.ambient_summary)}</div>`;
  const prompts = Array.isArray(d.prompt_messages) ? d.prompt_messages : [];
  if (prompts.length) {
    const text = prompts.map(m => m.content || '').join('\n\n');
    detailHtml += `<h4>ASR 原文片段（${d.ambient_transcript_chars || 0} 字）</h4><div class="debug-prompt-list"><div class="debug-prompt-text">${esc(text)}</div></div>`;
  }
  return `<div class="${d.has_error && !muted ? 'cr-syslog-entry error-entry' : 'cr-syslog-entry'}">
    <span class="cr-syslog-time">${d._ts}</span>
    <span class="cr-syslog-model">环境语音哨兵</span>
    <span class="ambient-log-status ${statusCls}">${esc(status)}</span>
    <span class="cr-syslog-tokens">${esc(reason)}${topic}</span>
    ${detailHtml ? `<button class="cr-syslog-detail-toggle" onclick="crToggleSysLogDetail('${detailId}')">详情 ▾</button>` : ''}
    ${detailHtml ? `<button class="cr-syslog-copy-btn" onclick="crCopySystemLogEntry('${d._id}')">复制全文</button>` : ''}
    ${detailHtml ? `<div class="cr-syslog-detail" id="${detailId}">${detailHtml}</div>` : ''}
  </div>`;
}

const _CR_CACHE_MISS_LABELS = {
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

const _CR_CACHE_SLOT_LABELS = {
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

function crBuildCarriedMemoriesSectionHtml(d) {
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
  const noteHtml = noteParts.length ? `<div class="syslog-note" style="margin-bottom:6px;">${_crSysEsc(noteParts.join(' · '))}</div>` : '';
  let sentHtml = '';
  if (hasFilterOrBackfill && sent.length) {
    sentHtml = '<div class="syslog-tool-lbl" style="margin-bottom:4px;">本次实际发送（含补位）</div>'
      + sent.map(m => (
        `<div class="debug-mem-item"><span class="type">${m?.backfilled ? '补位' : '本轮'}</span><span class="content">${_crSysEsc(m?.content || '')}</span></div>`
      )).join('');
  }
  let carriedHtml = '';
  if (carried.length) {
    const subLabel = sentHtml ? '<div class="syslog-tool-lbl" style="margin:6px 0 4px;">前序轮次沿用</div>' : '';
    carriedHtml = subLabel + carried.map(m => (
      `<div class="debug-mem-item"><span class="type">第 #${Number(m?.turn) || '?'} 轮</span><span class="content">${_crSysEsc(m?.content || '')}</span></div>`
    )).join('');
  }
  const title = carried.length ? `♻️ 热会话沿用记忆（${carried.length} 条，来自前序轮次）` : '♻️ 热会话记忆去重记录';
  return `<details class="syslog-section"><summary class="syslog-section-summary">${title}</summary><div class="syslog-section-body">${noteHtml}${sentHtml}${carriedHtml}</div></details>`;
}

function _crFormatCacheChars(chars) {
  const n = Number(chars) || 0;
  return n >= 1000 ? `${(n / 1000).toFixed(1)}k 字` : `${n} 字`;
}

function _crExtractEntryTokenCache(d) {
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

function crBuildCacheStatusHtml(d) {
  const env = d?.runtime_info?.environment;
  if (!env || typeof env !== 'object' || typeof env.session_reuse !== 'boolean') return '';
  if (env.session_reuse) {
    const turn = Number(env.thread_turn) || 1;
    const savedChars = Number(env.prompt_saved_chars ?? env.deduped_saved_chars ?? 0) || 0;
    const slots = Array.isArray(env.deduped_slots) ? env.deduped_slots : [];
    const slotNames = slots.map(s => {
      const base = String(s || '').replace(/#\d+$/, '');
      return _CR_CACHE_SLOT_LABELS[base] || base;
    }).filter(Boolean);
    const title = slotNames.length ? `已去重慢变块: ${slotNames.join('、')}` : '已复用热会话增量续写';
    const savedText = savedChars > 0 ? ` · 省 ${_crFormatCacheChars(savedChars)}` : '';
    return ` <span class="cr-syslog-mem" title="${_crSysEsc(title)}">⚡ 复用 #${turn}${_crSysEsc(savedText)}</span>`;
  }
  const rawReason = String(env.cache_miss_reason || '').trim();
  const reasonLabel = _CR_CACHE_MISS_LABELS[rawReason] || rawReason || '新会话';
  const title = rawReason ? `新建原因: ${rawReason}` : '新建 CLI 会话';
  return ` <span class="cr-syslog-mem none" title="${_crSysEsc(title)}">🔄 新建会话 (${_crSysEsc(reasonLabel)})</span>`;
}

function crBuildCacheSummaryBannerHtml(entries) {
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
    const tok = _crExtractEntryTokenCache(d);
    totalIn += tok.input;
    totalCached += tok.cached;
  }
  if (!tracked) return '';
  const reusePct = Math.round((reused * 100) / tracked);
  const parts = [`⚡ 上下文复用 ${reused}/${tracked} (${reusePct}%)`];
  if (totalIn > 0) parts.push(`缓存命中率 ${Math.round((totalCached * 100) / totalIn)}%`);
  if (savedChars > 0) parts.push(`累计省 ${_crFormatCacheChars(savedChars)}`);
  return `<div class="syslog-cache-summary cr-syslog-cache-summary" style="padding:6px 10px;border-bottom:1px solid var(--border);font-size:11px;color:var(--text2);background:var(--surface2, rgba(128,128,128,0.06));">${_crSysEsc(parts.join(' · '))}</div>`;
}

function crRenderSystemLogList() {
  const el = document.getElementById('crSysLogList');
  const countEl = document.getElementById('crSysLogCount');
  if (!el) return;
  const api = _crGetSysLogFilterApi();
  crSysLogFilter = api ? api.normalizeFilter(crSysLogFilter) : 'all';
  crRenderSystemLogFilters();
  const visibleLogs = api ? api.filterLogs(crSystemLogs, crSysLogFilter) : crSystemLogs;
  if (countEl) {
    countEl.textContent = api
      ? api.formatCountSummary({
          prefix: '当前聊天室',
          total: crSystemLogs.length,
          filteredCount: visibleLogs.length,
          activeFilter: crSysLogFilter,
          suffix: '',
          filteredSuffix: '',
        })
      : `当前聊天室 · ${crSystemLogs.length} 条`;
  }
  if (visibleLogs.length === 0) {
    const emptyText = api ? api.emptyMessage(crSystemLogs.length, crSysLogFilter) : '暂无日志';
    el.innerHTML = `<div class="cr-syslog-empty">${emptyText}</div>`;
    return;
  }

  const expanded = new Set([...el.querySelectorAll('.cr-syslog-detail.show')].map(node => node.id));
  const summaryHtml = crBuildCacheSummaryBannerHtml(visibleLogs);
  el.innerHTML = summaryHtml + visibleLogs.map(d => {
    const detailId = 'crsd_' + d._id;
    if (d.log_kind === 'ambient_voice') {
      return crBuildAmbientLogEntry(d, detailId);
    }
    const tokenText = crBuildTokenHtml(d.usage, d);
    const cacheText = crBuildCacheStatusHtml(d);
    const isError = !!d.has_error && !(api && typeof api.isMutedError === 'function' && api.isMutedError(d));
    const mems = Array.isArray(d.recalled_memories) ? d.recalled_memories : [];
    const carried = Array.isArray(d?.runtime_info?.environment?.carried_memories) ? d.runtime_info.environment.carried_memories : [];
    let memText = mems.length ? `🧠 召回 ${mems.length} 条记忆` : '🧠 无相关记忆';
    let memCls = mems.length ? 'cr-syslog-mem' : 'cr-syslog-mem none';
    let memTitle = '';
    if (carried.length) {
      memText = mems.length ? `🧠 召回 ${mems.length} 条 · 沿用 ${carried.length} 条` : `🧠 沿用 ${carried.length} 条记忆`;
      memCls = 'cr-syslog-mem';
      memTitle = ' title="沿用本热会话前序轮次召回的记忆"';
    }
    const detailHtml = crBuildSystemLogDetailHtml(d);
    const hasDetail = detailHtml.length > 0;
    const errorTag = isError ? '<span class="cr-syslog-error-tag">❌ 错误</span>' : '';
    const redactedTag = d.redacted ? '<span class="cr-syslog-redacted-tag">🔒 已脱敏</span>' : '';
    const entryCls = isError ? 'cr-syslog-entry error-entry' : 'cr-syslog-entry';
    return `<div class="${entryCls}">
      <span class="cr-syslog-time">${d._ts}</span>
      ${errorTag}
      ${redactedTag}
      <span class="cr-syslog-model">📦 ${esc(crLogTitle(d))}</span>
      ${d.source ? `<span class="cr-syslog-mem">${esc(d.source)}</span>` : ''}
      ${d.status ? `<span class="cr-syslog-mem">${esc(crSystemLogStatus(d.status))}${d.duration_seconds != null ? ` · ${d.duration_seconds} 秒` : ''}</span>` : ''}
      <span class="cr-syslog-tokens">${tokenText}</span>${cacheText}
      <span class="${memCls}"${memTitle}>${memText}</span>
      ${hasDetail ? `<button class="cr-syslog-detail-toggle" onclick="crToggleSysLogDetail('${detailId}')">详情 ▾</button>` : ''}
      ${hasDetail ? `<button class="cr-syslog-copy-btn" onclick="crCopySystemLogEntry('${d._id}')">复制全文</button>` : ''}
      ${hasDetail ? `<div class="cr-syslog-detail" id="${detailId}">${detailHtml}</div>` : ''}
    </div>`;
  }).join('');
  for (const id of expanded) if (document.getElementById(id)) crToggleSysLogDetail(id);
}

function crToggleSysLogDetail(id) {
  const el = document.getElementById(id);
  if (!el) return;
  el.classList.toggle('show');
  const btn = el.parentElement?.querySelector('.cr-syslog-detail-toggle');
  if (btn && btn.classList.contains('cr-syslog-detail-toggle')) {
    btn.textContent = el.classList.contains('show') ? '收起 ▴' : '详情 ▾';
  }
}

async function crOpenSystemLog() {
  _crMarkErrorsRead(crSystemLogs);
  crSysLogHasUnreadError = false;
  document.getElementById('crSysLogBtn')?.classList?.remove('cr-syslog-btn-flash');
  if (typeof SysLogArchive !== 'undefined' && typeof SysLogArchive.onOpen === 'function') {
    SysLogArchive.onOpen('chatroom', { defaultRoomId: currentRoom?.id || '' });
  }
  crRenderSystemLogList();
  document.getElementById('crSysLogModal')?.classList?.add('show');
  if (!currentRoom) return;
  const version = ++crLogLoadVersion, roomId = currentRoom.id;
  try {
    const response = await fetch('/api/system-logs?room_id='+encodeURIComponent(roomId),{cache:'no-store'});
    if (!response.ok) throw new Error('日志读取失败');
    const saved = await response.json();
    if (version !== crLogLoadVersion || roomId !== currentRoom?.id) return;
    saved.forEach(d => crAddSystemLog(d,false));
    _crMarkErrorsRead(crSystemLogs);
    crRenderSystemLogList();
  } catch (e) { if (version === crLogLoadVersion) toast('暂时无法读取已保存的日志'); }
}

function crCloseSystemLog() {
  document.getElementById('crSysLogModal')?.classList.remove('show');
}

async function crClearSystemLog() {
  if (!currentRoom) return;
  const roomId = currentRoom.id;
  ++crLogLoadVersion;
  try {
    const response = await fetch('/api/system-logs?room_id='+encodeURIComponent(roomId),{method:'DELETE'});
    if (!response.ok) throw new Error('日志清空失败');
  } catch (e) { toast('日志清空失败'); return; }
  if (roomId !== currentRoom?.id) return;
  ++crLogLoadVersion;
  crSystemLogs = [];
  crSysLogHasUnreadError = false;
  document.getElementById('crSysLogBtn')?.classList.remove('cr-syslog-btn-flash');
  crRenderSystemLogList();
}

function crClearSystemLogErrorMarks() {
  // 只清掉报错的红色标记，日志条目本身保留，详情里仍能看到错误原文。
  const filterApi = _crGetSysLogFilterApi();
  if (!filterApi || typeof filterApi.muteErrors !== 'function') {
    toast('功能暂时不可用，请刷新页面重试');
    return;
  }
  const muted = filterApi.muteErrors(crSystemLogs);
  _crMarkErrorsRead(crSystemLogs);
  crSysLogHasUnreadError = false;
  document.getElementById('crSysLogBtn')?.classList.remove('cr-syslog-btn-flash');
  crRenderSystemLogList();
  toast(muted > 0 ? `已清除 ${muted} 条报错的红色标记` : '当前没有需要清除的报错');
}

if (typeof SysLogArchive !== 'undefined' && typeof SysLogArchive.registerHost === 'function') {
  SysLogArchive.registerHost('chatroom', {
    renderDetailHtml: d => crBuildSystemLogDetailHtml(d),
    formatForCopy: d => crFormatSystemLogForCopy(d),
    formatStatus: s => crSystemLogStatus(s),
    toast: msg => (typeof toast === 'function' ? toast(msg) : undefined),
    getDefaultRoomId: () => currentRoom?.id || '',
  });
}

async function fetchChatroomModels() {
  const resp = await fetch('/api/models', { cache: 'no-store' });
  if (!resp.ok) throw new Error(`模型列表加载失败 (${resp.status})`);
  const models = await resp.json();
  if (!Array.isArray(models)) throw new Error('模型列表格式异常');
  chatroomModels = models;
  for (const [id, current] of [['setAionModel', chatroomModel], ['setConnorModel', chatroomConnorModel]]) {
    const select = document.getElementById(id);
    if (!select) continue;
    const selected = select.value || current;
    select.innerHTML = renderModelOptions(selected);
    select.value = selected;
  }
  crModelEffort();
}

async function fetchCurrentModel(configPromise) {
  const initial = { aion: chatroomModel, connor: chatroomConnorModel, order: chatroomReplyOrder };
  const results = await Promise.allSettled([
    fetchChatroomModels(),
    fetch('/api/conversations').then(resp => {
      if (!resp.ok) throw new Error(`会话列表加载失败 (${resp.status})`);
      return resp.json();
    }),
    Promise.resolve(configPromise || api('/config')).then(cfg => {
      if (typeof chatroomDefaultModel !== 'undefined' && cfg?.aion_model) chatroomDefaultModel = cfg.aion_model;
      if (typeof chatroomDefaultConnorModel !== 'undefined' && cfg?.connor_model) chatroomDefaultConnorModel = cfg.connor_model;
      const activeRoom = typeof currentRoom !== 'undefined' ? currentRoom : null;
      if (!activeRoom?.connor_model && cfg?.connor_model && chatroomConnorModel === initial.connor) chatroomConnorModel = cfg.connor_model;
      if (cfg?.reply_order && chatroomReplyOrder === initial.order) chatroomReplyOrder = cfg.reply_order;
      return cfg;
    }),
  ]);
  const activeRoom = typeof currentRoom !== 'undefined' ? currentRoom : null;
  if (!activeRoom?.aion_model && chatroomModel === initial.aion) {
    const cfg = results[2].status === 'fulfilled' ? results[2].value : null;
    const convs = results[1].status === 'fulfilled' ? results[1].value : null;
    chatroomModel = cfg?.aion_model || (Array.isArray(convs) && convs[0]?.model) || initial.aion;
  }
  for (const result of results) {
    if (result.status === 'rejected') console.warn('[chatroom models]', result.reason);
  }
  updateHeaderActions();
}

function renderModelOptions(selected) {
  const keys = chatroomModels.length ? chatroomModels.map(m => m.key) : [chatroomModel || 'Codex', 'Codex'];
  const uniqueKeys = [...new Set(keys.filter(Boolean))];
  const normalizedSelected = uniqueKeys.includes(selected)
    ? selected
    : String(selected || '').replace(/\s*\((Low|Medium|High|XHigh|Max)\)\s*$/i, '');
  return uniqueKeys.map(k => `<option value="${esc(k)}"${k === normalizedSelected ? ' selected' : ''}>${esc(k)}</option>`).join('');
}

function updateHeaderActions() {
  const isGroup = currentRoom && currentRoom.type === 'group';
  const isLegacyFull = typeof crRoomAccess !== 'function' || crRoomAccess(currentRoom) === 'full';
  const manualMode = isGroup && isLegacyFull && chatroomReplyOrder === 'manual';
  const anonActive = !!(isGroup && currentRoom?.group_options?.anonymous?.active);
  const speakers = Array.isArray(currentRoom?.current_speakers) ? currentRoom.current_speakers.map(m => m?.id) : null;
  if (aiChatBtn) aiChatBtn.style.display = isGroup ? '' : 'none';
  if (replyAionBtn) replyAionBtn.style.display = (manualMode && !anonActive && (!speakers || speakers.includes('aion'))) ? '' : 'none';
  if (replyConnorBtn) replyConnorBtn.style.display = (manualMode && !anonActive && (!speakers || speakers.includes('connor'))) ? '' : 'none';
  const reflectItem = document.getElementById('gcReflectPlusMenuItem');
  if (reflectItem) reflectItem.style.display = isGroup ? '' : 'none';
  if (typeof window !== 'undefined') window.GroupChatUpgrade?.syncRoomBanner?.(currentRoom);
}

// ══════════════════════════════════════════════════
//  房间列表
// ══════════════════════════════════════════════════

async function loadRooms() {
  const startedSeqs = typeof crRoomMutationSeq !== 'undefined' ? { ...crRoomMutationSeq } : {};
  const fetched = await api('/rooms');
  for (const room of fetched) crRememberResidentNames(room.members);
  rooms = typeof crMergeFetchedRooms === 'function' ? crMergeFetchedRooms(fetched, startedSeqs) : fetched;
  for (const room of rooms) {
    if (typeof crSyncRoomMembersState === 'function') {
      crSyncRoomMembersState(room.id, room, {
        syncModelSelects: false,
        fullRoom: true,
        expectedMutationSeq: startedSeqs[room.id] || 0,
      });
    } else if (currentRoom?.id === room.id) {
      currentRoom = room;
      if (typeof roomTitleEl !== 'undefined' && roomTitleEl && room.title) roomTitleEl.textContent = room.title;
    }
  }
  renderRoomList();
}

// 当前窗口能用哪些功能：新居民单聊只开放聊天，原两人的专属功能按 data-full-access-only 收起。
function crRecordOnly() {
  return !!currentRoom?.steward && localStorage.getItem('steward:' + currentRoom.id) === 'record';
}

function crToggleStewardMode() {
  if (!currentRoom?.steward || isSending) return;
  localStorage.setItem('steward:' + currentRoom.id, crRecordOnly() ? 'ask' : 'record');
  crApplyRoomAccess();
  toast(crRecordOnly() ? '只保存，不回复' : '管家会回复');
}

function crApplyRoomAccess(room = currentRoom) {
  const mode = document.getElementById('stewardMode');
  if (mode) {
    mode.hidden = !room?.steward;
    mode.textContent = crRecordOnly() ? '记一笔' : '问管家';
    mode.setAttribute('aria-pressed', String(crRecordOnly()));
    mode.title = crRecordOnly() ? '切换到问管家' : '切换到记一笔';
  }
  document.body.dataset.roomAccess = crRoomAccess(room);
  const lifeShortcut = document.getElementById('crStewardLifeShortcut');
  if (lifeShortcut) lifeShortcut.hidden = !room?.steward;
  const digestField = document.getElementById('fieldResidentDigest');
  if (digestField) {
    const actor = room?.resident_direct?.id;
    digestField.hidden = !actor || !!room?.steward;
    const button = document.getElementById('residentDigestBtn');
    button.disabled = crPendingResidentDigests.has(actor);
    button.textContent = button.disabled ? '正在整理居民记忆…' : '整理居民记忆';
  }
}

let activeTab = 'group';

function crSetPeerDmSurface(open) {
  if (open && activeTab !== 'group') return;
  if (crPeerDmSelected === open) return;
  crPeerDmSelected = open;
  document.body.classList.toggle('peer-dm-surface', open);
  for (const [id, active] of [['peerDmGroupTab', !open], ['peerDmOpen', open]]) {
    const tab = document.getElementById(id);
    tab?.classList.toggle('active', active);
    tab?.setAttribute('aria-pressed', String(active));
  }
  window.PeerDmRoom?.setVisible(open);
  if (!open) renderRoomList();
  crAmbientSyncRunning().catch(() => {});
}

function crApplyRoomSurface(type) {
  activeTab = type === 'connor_1v1' ? type : 'group';
  const lumi = activeTab === 'connor_1v1';
  document.body.dataset.chatroomSurface = lumi ? 'lumi' : 'group';
  // 单聊列表里有新居民的窗口时不再只叫“Lumi 私聊”。
  const residentsHere = rooms.some(room => crIsResident(crDirectPartner(room)));
  document.title = lumi ? (residentsHere ? '私聊' : 'Lumi 私聊') : '聊天室';
  const title = document.getElementById('chatroomListTitle');
  if (title) title.textContent = document.title;
  const url = new URL(location.href);
  if (lumi) url.searchParams.set('view', 'lumi');
  else url.searchParams.delete('view');
  if (url.href !== location.href) history.replaceState(history.state, '', url.href);
  renderRoomList();
}

function switchTab(tab) {
  activeTab = tab;
  document.querySelectorAll('.room-tab').forEach(el => {
    if (el.dataset.tab) el.classList.toggle('active', !crPeerDmSelected && el.dataset.tab === tab);
  });
  renderRoomList();
}

function renderRoomList() {
  const filtered = rooms.filter(r => r.type === activeTab);
  if (!crPeerDmSelected && typeof window !== 'undefined') window.WindowTocUI?.setListCount?.(filtered.length);
  const currentKind = activeTab === 'connor_1v1' ? 'lumi' : 'chatroom';
  const unreadIds = window.AionMessageNotifications?.getUnreadScopes?.(currentKind) || new Set();
  const unreadCount = filtered.filter(r => unreadIds.has(r.id)).length;
  const hasOtherUnread = filtered.some(r => unreadIds.has(r.id) && r.id !== currentRoom?.id);
  const menuToggleBtn = document.getElementById('menuBtn');
  if (menuToggleBtn) {
    menuToggleBtn.classList.toggle('has-unread', hasOtherUnread);
  }
  const kindLabel = activeTab === 'connor_1v1' ? '私聊' : '群聊';
  const unreadBarHtml = unreadCount > 0
    ? `<div class="sidebar-unread-bar" role="status"><span class="sidebar-unread-bar-label"><span class="scope-unread-dot" aria-hidden="true"></span><span>${unreadCount} 个未读${kindLabel}</span></span><button type="button" class="sidebar-unread-clear" onclick="crMarkAllRoomsRead(this)">全部已读</button></div>`
    : '';
  roomListEl.innerHTML = unreadBarHtml + filtered.map(r => {
    const active = currentRoom && currentRoom.id === r.id ? 'active' : '';
    const isUnread = unreadIds.has(r.id);
    const typeBadge = r.type === 'connor_1v1'
      ? '<span class="type-badge connor">私聊</span>'
      : '<span class="type-badge group">群聊</span>';
    return `
      <div class="room-item ${active}${isUnread ? ' has-unread' : ''}" data-room-id="${esc(r.id)}"${isUnread ? ' data-unread="1"' : ''} onclick="selectRoom('${r.id}')">
        ${isUnread ? '<span class="scope-unread-dot" aria-hidden="true"></span>' : ''}
        ${typeBadge}
        <span class="title">${esc(r.title)}</span>
        <span class="msg-count">${r.message_count || 0}</span>
        <button class="del-btn" onclick="event.stopPropagation(); deleteRoom('${r.id}')" title="删除">✕</button>
      </div>`;
  }).join('');
  if (!filtered.length) {
    roomListEl.innerHTML = '<div style="padding:20px;text-align:center;color:var(--text3);font-size:13px;">暂无' + (activeTab === 'group' ? '群聊' : '私聊') + '</div>';
  }
}

async function crMarkAllRoomsRead(btn) {
  if (btn) {
    btn.disabled = true;
    btn.textContent = '处理中…';
  }
  const kind = activeTab === 'connor_1v1' ? 'lumi' : 'chatroom';
  try {
    await window.AionMessageNotifications?.markAllRead?.(kind);
    renderRoomList();
    if (typeof showToast === 'function') {
      showToast(kind === 'lumi' ? '已将全部私聊标为已读' : '已将全部群聊标为已读');
    }
  } finally {
    if (btn && btn.isConnected) {
      btn.disabled = false;
      btn.textContent = '全部已读';
    }
  }
}

async function crDirectCandidates() {
  try {
    const list = await api('/residents');
    if (!Array.isArray(list)) return [];
    crRememberResidentNames(list);
    return list;
  } catch (e) {
    return [];
  }
}

// 有新居民可选时先选单聊对象（底部操作表，沿用 image-save-menu 的样式）；只有 Lumi 时照旧直接建。
function crPickDirectResident(candidates) {
  document.querySelector('.image-save-menu-overlay')?.remove();
  const overlay = document.createElement('div');
  overlay.className = 'image-save-menu-overlay';
  const sheet = document.createElement('div');
  sheet.className = 'image-save-menu';
  sheet.setAttribute('role', 'dialog');
  sheet.setAttribute('aria-label', '选择私聊对象');
  const close = () => overlay.remove();
  for (const candidate of candidates) {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = `和 ${crName(candidate.id)} 私聊`;
    button.addEventListener('click', () => {
      close();
      createRoom('connor_1v1', candidate.id);
    });
    sheet.appendChild(button);
  }
  const cancel = document.createElement('button');
  cancel.type = 'button';
  cancel.textContent = '取消';
  cancel.addEventListener('click', close);
  sheet.appendChild(cancel);
  overlay.appendChild(sheet);
  overlay.addEventListener('click', e => { if (e.target === overlay) close(); });
  overlay.addEventListener('keydown', e => { if (e.key === 'Escape') close(); });
  document.body.appendChild(overlay);
  requestAnimationFrame(() => overlay.classList.add('active'));
  sheet.querySelector('button')?.focus();
}

// 从群聊进入某位居民的私聊：有单聊窗口就切过去，没有再新建。
async function crOpenResidentDirect(resident) {
  const existing = rooms.filter(room => crDirectPartner(room) === resident)
    .sort((a, b) => (b.updated_at || 0) - (a.updated_at || 0))[0];
  if (existing) {
    await selectRoom(existing.id);
    return;
  }
  await createRoom('connor_1v1', resident);
}

async function createRoom(type, resident = '') {
  if (type === 'group' && !resident && typeof window !== 'undefined' && window.GroupChatUpgrade?.openCreateGroupDialog) {
    const opened = await window.GroupChatUpgrade.openCreateGroupDialog();
    if (opened) return;
  }
  if (type === 'connor_1v1' && !resident) {
    const candidates = await crDirectCandidates();
    if (candidates.some(candidate => crIsResident(candidate.id))) {
      crPickDirectResident(candidates);
      return;
    }
  }
  const now = new Date();
  const dateStr = `${now.getFullYear()}-${now.getMonth() + 1}-${now.getDate()}`;
  const label = type === 'connor_1v1' ? '私聊' : '群聊';
  const withResident = type === 'connor_1v1' && crIsResident(resident);
  const title = withResident ? `和 ${crName(resident)} 私聊` : `${label} ${dateStr}`;
  const result = await api('/rooms', {
    method: 'POST',
    body: JSON.stringify(withResident ? { title, type, resident } : { title, type }),
  });
  if (result.error) {
    // connor_1v1 已存在，直接切过去
    if (result.existing_id) {
      switchTab(type);
      selectRoom(result.existing_id);
      closeSidebar();
    } else {
      toast(result.error);
    }
    return;
  }
  switchTab(type);
  await loadRooms();
  selectRoom(result.id);
  closeSidebar();
}

async function deleteRoom(roomId) {
  const confirmed = typeof aionConfirm === 'function'
    ? await aionConfirm('确定删除此聊天室？消息和记忆将一并删除。', { title: '删除聊天室', confirmText: '删除', danger: true })
    : confirm('确定删除此聊天室？消息和记忆将一并删除。');
  if (!confirmed) return;
  await api(`/rooms/${roomId}`, { method: 'DELETE' });
  if (currentRoom && currentRoom.id === roomId) {
    currentRoom = null;
    crApplyRoomAccess();
    renderEmptyChat();
    if (typeof window !== 'undefined') window.WindowTocUI?.setScope?.('');
  }
  await loadRooms();
}

const CR_INTIMACY_KEY_PREFIX = 'aionshome_intimacy_room_v1:';

function crIntimacyStorageKey(roomId) {
  return CR_INTIMACY_KEY_PREFIX + String(roomId || '');
}

function crIntimacyEnabled(roomId) {
  return !!roomId && localStorage.getItem(crIntimacyStorageKey(roomId)) === '1';
}

function crApplyIntimacyState(data = {}) {
  const toggle = document.getElementById('setIntimacySkillEnabled');
  const status = document.getElementById('crIntimacySkillStatus');
  const startBtn = document.getElementById('crIntimacyStartBtn');
  const previewBtn = document.getElementById('crIntimacyPreviewBtn');
  const enabled = !!data.enabled;
  const state = data.state || (enabled ? 'armed' : 'off');
  if (toggle) toggle.checked = enabled;
  if (status) {
    const seen = new Set(Array.isArray(data.seen_actors) ? data.seen_actors : []);
    let receipt = '';
    if (state === 'active') {
      if (currentRoom?.type === 'group') {
        const aionName = crAiName || 'AI';
        const connorName = crConnorName || '第二AI';
        if (seen.has('aion') && seen.has('connor')) receipt = ' · 双人已读取';
        else if (seen.has('aion')) receipt = ` · ${aionName}已读取 · ${connorName}等待`;
        else if (seen.has('connor')) receipt = ` · ${connorName}已读取 · ${aionName}等待`;
        else receipt = ' · 等待读取';
      } else {
        receipt = seen.has('connor') ? ' · 已读取' : ' · 等待读取';
      }
    }
    status.textContent = (state === 'active' ? '进行中' : (state === 'armed' ? '待机' : '关闭')) + receipt;
  }
  if (startBtn) {
    startBtn.style.display = enabled ? 'block' : 'none';
    startBtn.textContent = state === 'active' ? '换一套玩法' : '开始本轮';
    startBtn.disabled = false;
  }
  if (previewBtn) previewBtn.disabled = state !== 'active';
}

async function crSyncIntimacy(roomId) {
  if (!roomId) return;
  const enabled = crIntimacyEnabled(roomId);
  try {
    const state = await api('/rooms/' + encodeURIComponent(roomId) + '/intimacy');
    if (currentRoom?.id === roomId) crApplyIntimacyState(state);
  } catch (e) {
    crApplyIntimacyState({ enabled, state: enabled ? 'armed' : 'off' });
    console.warn('[intimacy] room sync failed:', e);
  }
}

async function crToggleIntimacySkill() {
  if (!currentRoom) return;
  const enabled = !!document.getElementById('setIntimacySkillEnabled')?.checked;
  localStorage.setItem(crIntimacyStorageKey(currentRoom.id), enabled ? '1' : '0');
  try {
    const state = await api('/rooms/' + encodeURIComponent(currentRoom.id) + '/intimacy', {
      method: 'PUT',
      body: JSON.stringify({ enabled }),
    });
    crApplyIntimacyState(state);
  } catch (e) {
    crApplyIntimacyState({ enabled, state: enabled ? 'armed' : 'off' });
    console.warn('[intimacy] room toggle failed:', e);
  }
}

async function crStartIntimacyRound() {
  if (!currentRoom || !document.getElementById('setIntimacySkillEnabled')?.checked) return;
  const btn = document.getElementById('crIntimacyStartBtn');
  if (btn) btn.disabled = true;
  try {
    const state = await api('/rooms/' + encodeURIComponent(currentRoom.id) + '/intimacy/start', {
      method: 'POST',
      body: JSON.stringify({}),
    });
    crApplyIntimacyState(state);
  } catch (e) {
    if (btn) btn.disabled = false;
    console.warn('[intimacy] room start failed:', e);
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

async function crOpenIntimacyPreview() {
  if (!currentRoom) return;
  const modal = document.getElementById('crIntimacyPreviewModal');
  const content = document.getElementById('crIntimacyPreviewContent');
  const hint = document.getElementById('crIntimacyPreviewHint');
  if (modal) modal.classList.add('show');
  if (content) content.textContent = '正在翻开本轮卡片…';
  if (hint) hint.textContent = '';
  try {
    const preview = await api('/rooms/' + encodeURIComponent(currentRoom.id) + '/intimacy/preview');
    if (content) {
      if (preview?.card) renderIntimacyPreviewCard(content, preview.card);
      else content.textContent = '当前还没有抽取玩法。';
    }
    if (hint) hint.textContent = preview?.reroll_queued ? '新玩法已排队，会在当前回复完成后生效。' : '';
  } catch (e) {
    if (content) content.textContent = '暂时无法读取本轮玩法。';
    console.warn('[intimacy] room preview failed:', e);
  }
}

function crCloseIntimacyPreview() {
  document.getElementById('crIntimacyPreviewModal')?.classList.remove('show');
}

async function crRerollIntimacyPreview() {
  if (!currentRoom) return;
  const btn = document.getElementById('crIntimacyPreviewRerollBtn');
  if (btn) btn.disabled = true;
  try {
    const state = await api('/rooms/' + encodeURIComponent(currentRoom.id) + '/intimacy/start', {
      method: 'POST',
      body: JSON.stringify({}),
    });
    crApplyIntimacyState(state);
    await crOpenIntimacyPreview();
  } catch (e) {
    console.warn('[intimacy] room preview reroll failed:', e);
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function selectRoom(roomId) {
  document.getElementById('chatroomReplyPreparation')?.remove();
  const room = rooms.find(r => r.id === roomId);
  if (!room) return;
  crSetPeerDmSurface(false);
  if (room.type !== activeTab) crApplyRoomSurface(room.type);
  if (currentRoom?.id !== roomId) {
    if (typeof crSettingsLoadingRoomId !== 'undefined' && crSettingsLoadingRoomId) closeSettings();
    crSystemLogs = [];
    crSysLogHasUnreadError = false;
    document.getElementById('crSysLogBtn')?.classList.remove('cr-syslog-btn-flash');
    ++crLogLoadVersion;
    crCloseSystemLog();
  }
  currentRoom = room;
  crRememberResidentNames(room.members);
  crApplyRoomAccess();
  oldestMsgTs = null;
  oldestMsgId = "";
  newestMsgTs = null;
  newestMsgId = "";
  if (typeof crHistoryPager !== 'undefined') crHistoryPager?.resetToLatest();
  chatroomModel = room.aion_model || chatroomDefaultModel || chatroomModel;
  chatroomConnorModel = room.connor_model || chatroomDefaultConnorModel || chatroomConnorModel;
  crApplyIntimacyState({
    enabled: crIntimacyEnabled(roomId),
    state: crIntimacyEnabled(roomId) ? 'armed' : 'off',
  });
  crSyncIntimacy(roomId);
  window.AionRps?.refresh();
  window.AionCellarBar?.refresh();
  crRenderProactiveOrbit();
  // 自动切换到对应 tab
  if (activeTab !== room.type) switchTab(room.type);
  else renderRoomList();
  roomTitleEl.textContent = room.title;
  // 退出语音模式（如果在语音模式中切换房间）
  if (_crVoiceMode) {
    _crVoiceMode = false;
    document.getElementById('crVoiceModeRow').classList.remove('active');
  }
  composer.style.display = 'flex';
  updateHeaderActions();
  resetChatSearch();
  if (typeof window !== 'undefined') window.WindowTocUI?.setScope?.(roomId);
  await loadMessages();
  crAmbientSyncRunning();
  closeSidebar();
}

// ══════════════════════════════════════════════════
//  消息
// ══════════════════════════════════════════════════

async function loadMessages() {
  return crFetchRoomMessages({ force: true, snapshot: true, scroll: true });
}

async function refreshCurrentChatroomFromServer(options = {}) {
  if (!currentRoom) return false;
  window.AionRps?.refresh({live:true});
  window.AionCellarBar?.refresh();
  // Android resume and reconnect can arrive together. Share both requests.
  if (!options.force && crRoomMessageLoad?.roomId === currentRoom.id) return crRoomMessageLoad.promise;
  const roomId = currentRoom.id;
  const messagePromise = crFetchRoomMessages(options);
  const load = crRoomMessageLoad;
  const startedSeqs = typeof crRoomMutationSeq !== 'undefined' ? { ...crRoomMutationSeq } : {};
  api('/rooms', { cache: 'no-store' }).then(result => {
    if (currentRoom?.id === roomId && load.generation === crRoomMessageGeneration) {
      rooms = crMergeFetchedRooms(result, startedSeqs);
      for (const item of rooms) {
        crRememberResidentNames(item.members);
        crSyncRoomMembersState(item.id, item, {
          syncModelSelects: false,
          fullRoom: true,
          expectedMutationSeq: startedSeqs[item.id] || 0,
        });
      }
      const room = rooms.find(r => r.id === roomId);
      if (room && activeTab !== room.type) switchTab(room.type);
      else renderRoomList();
    }
  }).catch(e => console.warn('[chatroom] refresh rooms failed:', e));
  return messagePromise;
}
window.refreshCurrentChatroomFromServer = refreshCurrentChatroomFromServer;

function crFetchRoomMessages(options = {}) {
  if (!currentRoom) return Promise.resolve(false);
  const roomId = currentRoom.id;
  if (!options.force && crRoomMessageLoad?.roomId === roomId) return crRoomMessageLoad.promise;
  const load = { roomId, generation: ++crRoomMessageGeneration, promise: null };
  crRoomMessageLoad = load;
  const isCurrent = () => crRoomMessageLoad === load && currentRoom?.id === roomId;
  const snapshotKey = `chatroom_messages_snapshot_v1_${roomId}`;

  // A preserved room already contains live messages. Never replace them with
  // an older disk snapshot just because the user selects that room again.
  if (options.snapshot && crRenderedRoomId !== roomId) {
    let messages = [];
    let savedAt = 0;
    try {
      const bridge = window.top?.AppSharedData || window.AppSharedData;
      const candidates = [bridge?.get?.(snapshotKey), localStorage.getItem(snapshotKey)]
        .map(raw => { try { return JSON.parse(raw || 'null'); } catch(e) { return null; } })
        .filter(item => Array.isArray(item?.messages))
        .sort((a, b) => Number(b.savedAt || 0) - Number(a.savedAt || 0));
      messages = candidates[0]?.messages || [];
      savedAt = Number(candidates[0]?.savedAt || 0);
    } catch(e) {}
    renderMessages(messages);
    window.resetAionNativeMessages?.(savedAt);
    scrollToBottom(true);
  }

  window.onAionNativeMessages?.();
  load.promise = (async () => {
    for (let attempt = 0; attempt < 3; attempt++) {
      const revision = crMessageRevision;
      const msgs = await api(`/rooms/${roomId}/messages?limit=100`, { cache: 'no-store' });
      if (!isCurrent()) return false;
      // A live create/edit/delete crossed this request. Re-read instead of
      // guessing whether the HTTP snapshot or the event is newer.
      if (revision !== crMessageRevision) continue;
      crLatestPageIds = new Set(msgs.map(m => m?.id).filter(Boolean));
      if (crSupportsOfflineCache(currentRoom)) {
        window.AionOfflineChat?.page('room:' + roomId, currentRoom.title, msgs, {limit: 100, roomType: currentRoom.type});
      }
      if (!options.snapshot && !options.replaceHistory && (isSending || isAiChatting || isReplyOnce)) {
        msgs.forEach(crApplyReceivedMessage);
        return true;
      }
      const inHistorySlice = typeof crHistoryPager !== 'undefined' && !!crHistoryPager?.hasNewer;
      const hasScrollBox = typeof messagesEl !== 'undefined' && !!messagesEl && typeof messagesEl.scrollHeight === 'number';
      const awayFromBottom = hasScrollBox && (messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight) >= 180;
      // 后台重读（回到前台、断线补读）不打断正在看的历史：只合并变化、提示新消息。
      // 进房间（snapshot）与主动回到最新（replaceHistory）才整页换成最新消息。
      if (!options.snapshot && !options.replaceHistory
          && crRenderedRoomId === roomId && (inHistorySlice || awayFromBottom)) {
        const prevScrollTop = hasScrollBox ? messagesEl.scrollTop : 0;
        const latestIds = new Set(msgs.map(m => m?.id).filter(Boolean));
        const existingMsgs = Object.values(crMessagesById);
        const hasOverlap = existingMsgs.some(m => m?.id && latestIds.has(m.id));
        const hasGap = !inHistorySlice && msgs.length >= 100 && existingMsgs.length > 0 && !hasOverlap;
        const compareCursor = (aTs, aId, bTs, bId) => {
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
        };
        if (inHistorySlice || hasGap) {
          if (hasGap && typeof crHistoryPager !== 'undefined') {
            crHistoryPager.enterHistorySlice?.({ hasNewer: true });
          }
          for (const msg of msgs) {
            if (!msg?.id) continue;
            const existing = crMessagesById[msg.id];
            if (existing) {
              if (JSON.stringify(existing) !== JSON.stringify(msg) && typeof crApplyReceivedMessage === 'function') {
                crApplyReceivedMessage(msg);
              }
            } else {
              const seen = typeof crFinalMessageIds !== 'undefined' && crFinalMessageIds?.has?.(msg.id);
              if (!seen) {
                if (typeof crFinalMessageIds !== 'undefined') crFinalMessageIds?.add?.(msg.id);
                if (typeof crHistoryPager !== 'undefined') crHistoryPager.onLiveMessageWhileInHistory?.();
              }
            }
          }
        } else if (msgs.length === 0) {
          if (existingMsgs.length > 0) {
            oldestMsgTs = null;
            oldestMsgId = "";
            newestMsgTs = null;
            newestMsgId = "";
            noMoreMessages = true;
            renderMessages([]);
          }
        } else {
          const fullWindow = msgs.length < 100;
          const head = msgs[0];
          for (const existing of existingMsgs) {
            if (!existing?.id || latestIds.has(existing.id)) continue;
            const insideWindow = fullWindow
              || (head && compareCursor(existing.created_at, existing.id, head.created_at, head.id) > 0);
            if (insideWindow) {
              delete crMessagesById[existing.id];
              window.AionOfflineChat?.remove?.('room:' + roomId, existing.id);
              if (hasScrollBox && typeof messagesEl.querySelector === 'function') {
                messagesEl.querySelector(`[data-msg-id="${existing.id}"]`)?.remove?.();
              }
            }
          }
          for (const msg of msgs) {
            if (!msg?.id) continue;
            const existing = crMessagesById[msg.id];
            if (!existing || JSON.stringify(existing) !== JSON.stringify(msg)) {
              if (typeof crApplyReceivedMessage === 'function') crApplyReceivedMessage(msg);
              else crMessagesById[msg.id] = msg;
            }
          }
          if (fullWindow) noMoreMessages = true;
          const last = msgs[msgs.length - 1];
          if (last && (newestMsgTs == null || compareCursor(last.created_at, last.id, newestMsgTs, newestMsgId) >= 0)) {
            newestMsgTs = last.created_at;
            newestMsgId = last.id || "";
          }
        }
        if (hasScrollBox) messagesEl.scrollTop = prevScrollTop;
        if (typeof crHistoryPager !== 'undefined') crHistoryPager?.updateButton?.();
        if (!window.AionOfflineChat?.isOffline?.()) try {
          const payload = JSON.stringify({ savedAt: Date.now(), messages: msgs });
          if (payload.length < 900000) {
            localStorage.setItem(snapshotKey, payload);
            const bridge = window.top?.AppSharedData || window.AppSharedData;
            bridge?.put?.(snapshotKey, payload);
          }
        } catch(e) {}
        return true;
      }
      oldestMsgTs = msgs[0]?.created_at || null;
      oldestMsgId = msgs[0]?.id || "";
      newestMsgTs = msgs[msgs.length - 1]?.created_at || null;
      newestMsgId = msgs[msgs.length - 1]?.id || "";
      noMoreMessages = msgs.length < 100;
      loadingOlder = false;
      const displayed = Object.values(crMessagesById);
      if (options.snapshot || options.replaceHistory || crRenderedRoomId !== roomId || JSON.stringify(displayed) !== JSON.stringify(msgs)) {
        renderMessages(msgs);
      }
      if (typeof crHistoryPager !== 'undefined') {
        crHistoryPager?.resetToLatest({ fromLatestFetch: !!options._fromBackToLatest });
      }
      if (options.scroll) scrollToBottom(true);
      if (!window.AionOfflineChat?.isOffline?.()) try {
        const payload = JSON.stringify({ savedAt: Date.now(), messages: msgs });
        if (payload.length < 900000) {
          localStorage.setItem(snapshotKey, payload);
          const bridge = window.top?.AppSharedData || window.AppSharedData;
          bridge?.put?.(snapshotKey, payload);
        }
      } catch(e) {}
      return true;
    }
    // A burst of live updates can overlap several reads. Keep the live view
    // and retry after the burst instead of repainting an obsolete snapshot.
    setTimeout(() => {
      if (currentRoom?.id === roomId && load.generation === crRoomMessageGeneration && !crRoomMessageLoad) {
        refreshCurrentChatroomFromServer(options);
      }
    }, 500);
    return false;
  })().catch(e => {
    console.warn('[chatroom] refresh current room failed:', e);
    return false;
  }).finally(() => {
    if (crRoomMessageLoad === load) crRoomMessageLoad = null;
  });
  return load.promise;
}

async function loadOlderMessages() {
  if (!currentRoom || noMoreMessages || loadingOlder || !oldestMsgTs) return;
  loadingOlder = true;
  // 记住当前滚动高度以便加载后保持位置
  const prevHeight = messagesEl.scrollHeight;
  const room = currentRoom;
  let msgs;
  try {
    const beforeId = oldestMsgId ? '&before_id=' + encodeURIComponent(oldestMsgId) : '';
    msgs = await api(`/rooms/${room.id}/messages?limit=50&before=${oldestMsgTs}${beforeId}`);
  } finally {
    if (currentRoom?.id === room.id) loadingOlder = false;
  }
  if (currentRoom?.id !== room.id) return;
  if (crSupportsOfflineCache(room)) {
    window.AionOfflineChat?.page('room:' + room.id, currentRoom.title, msgs, {older: true});
  }
  if (!msgs || !msgs.length) {
    noMoreMessages = true;
    loadingOlder = false;
    return;
  }
  if (msgs.length < 50) noMoreMessages = true;
  oldestMsgTs = msgs[0].created_at;
  oldestMsgId = msgs[0].id;
  // 将旧消息插入到顶部
  const fragment = document.createDocumentFragment();
  msgs.forEach(m => {
    if (m.id) crMessagesById[m.id] = m;
    const div = document.createElement('div');
    div.innerHTML = msgHTML(m);
    fragment.appendChild(div.firstElementChild);
  });
  messagesEl.prepend(fragment);
  // 保持滚动位置
  messagesEl.scrollTop = messagesEl.scrollHeight - prevHeight;
  loadingOlder = false;
}

const crHistoryPager = typeof ChatHistoryPager !== 'undefined'
  ? ChatHistoryPager.create({
      pageSize: 50,
      useDomNewerBar: true,
      getScopeId: () => currentRoom?.id || '',
      getContainer: () => messagesEl,
      getButton: () => document.getElementById('backToLatestBtn'),
      hasMessages: () => Object.keys(crMessagesById).length > 0,
      getNewestCursor: () => (newestMsgTs != null && newestMsgId ? { ts: newestMsgTs, id: newestMsgId } : null),
      fetchNewer: (roomId, cursor) => api(
        `/rooms/${encodeURIComponent(roomId)}/messages?limit=50&after=${encodeURIComponent(cursor.ts)}&after_id=${encodeURIComponent(cursor.id)}`
      ),
      applyNewer: (msgs) => {
        const last = msgs[msgs.length - 1];
        if (last) {
          newestMsgTs = last.created_at;
          newestMsgId = last.id || "";
        }
        const unseen = msgs.filter(m => !m?.id || !crMessagesById[m.id]);
        if (!unseen.length) return;
        unseen.forEach(m => { if (m.id) crMessagesById[m.id] = m; });
        const displayMessages = crMessagesForDisplay(unseen);
        const fragment = document.createDocumentFragment();
        displayMessages.forEach((m, index) => {
          const div = document.createElement('div');
          div.innerHTML = msgHTML(m, displayMessages[index + 1]);
          if (div.firstElementChild) fragment.appendChild(div.firstElementChild);
        });
        messagesEl.querySelectorAll('.load-newer-bar').forEach(node => node.remove());
        messagesEl.appendChild(fragment);
        crMessageRevision++;
      },
      fetchAndApplyLatest: async () => {
        return await crFetchRoomMessages({
          force: true,
          snapshot: false,
          scroll: true,
          replaceHistory: true,
          _fromBackToLatest: true,
        });
      },
      onLoadOlder: () => loadOlderMessages(),
      onCancelJump: () => { crSearchJumpReqSeq++; },
    })
  : null;

function loadNewerMessages() { return crHistoryPager?.loadNewer(); }
function updateBackToLatestBtn() { return crHistoryPager?.updateButton(); }
function backToLatestMessages() { return crHistoryPager?.backToLatest(); }

function resetChatSearch() {
  chatSearchKeyword = '';
  if (chatSearchInput) chatSearchInput.value = '';
  if (chatSearchMeta) chatSearchMeta.textContent = currentRoom ? '输入关键词后回车' : '先选择一个聊天室';
  if (chatSearchResults) chatSearchResults.innerHTML = '';
  chatSearchPanel?.classList.remove('show');
}

function openChatSearch() {
  if (!currentRoom) {
    toast('先选择一个聊天室');
    return;
  }
  chatSearchPanel?.classList.add('show');
  setTimeout(() => chatSearchInput?.focus(), 0);
}

function closeChatSearch() {
  chatSearchPanel?.classList.remove('show');
}

let chatroomSidebarSearch = null;
function ensureChatroomSidebarSearch() {
  if (chatroomSidebarSearch || !window.AionSidebarSearch?.create) return chatroomSidebarSearch;
  chatroomSidebarSearch = window.AionSidebarSearch.create({
    id: 'chatroomSidebarSearchOverlay',
    getContext: () => {
      const isDirect = activeTab === 'connor_1v1';
      const scopedRooms = (Array.isArray(rooms) ? rooms : []).filter(r => r.type === activeTab);
      const activeRoom = currentRoom && currentRoom.type === activeTab && !crPeerDmSelected ? currentRoom : null;
      return {
        source: isDirect ? 'direct' : 'group',
        allLabel: isDirect ? '全部私聊' : '全部群聊',
        currentLabel: isDirect ? '当前私聊' : '当前聊天室',
        currentTargetId: activeRoom?.id || '',
        items: scopedRooms.map(r => ({
          id: r.id,
          title: r.title || (isDirect ? '私聊' : '群聊'),
          msgCount: Number(r.msg_count || 0) || 0,
        })),
      };
    },
    onSelectTarget: async roomId => {
      if (!roomId) return;
      await selectRoom(roomId);
    },
    onSelectMessage: async item => {
      if (!item?.target_id || !item?.id) return;
      if (currentRoom?.id !== item.target_id || crPeerDmSelected) {
        await selectRoom(item.target_id);
      } else if (typeof sidebarMobile !== 'undefined' && sidebarMobile?.matches) {
        closeSidebar();
      }
      await jumpToChatSearchResult(item.id, item.target_id);
    },
  });
  return chatroomSidebarSearch;
}

function openChatroomSidebarSearch(trigger) {
  ensureChatroomSidebarSearch()?.open({ trigger });
}

function crMsgSelector(msgId) {
  const safeId = window.CSS?.escape ? CSS.escape(String(msgId)) : String(msgId).replace(/\\/g, '\\\\').replace(/"/g, '\\"');
  return `[data-msg-id="${safeId}"]`;
}

const CR_LEGACY_COMMAND_SYSTEM_NOTICE_RE = /^(?:🎵\s+.+点了一首|(?:⏰|📅|👀)\s*【[^】]+】设定了|📊\s+.+查看了用户动态|💾\s+.+记住了)/;

function crIsAiSender(sender) {
  return sender === 'aion' || sender === 'connor' || crIsResident(sender) || (typeof sender === 'string' && sender.startsWith('anon:'));
}

function crSystemNoticeAfterMsgId(m) {
  if (!m || m.sender !== 'system' || !Array.isArray(m.attachments)) return '';
  const marker = m.attachments.find(a => a && typeof a === 'object' && a.type === 'system_notice_order' && a.after_msg_id);
  return marker ? String(marker.after_msg_id) : '';
}

function crSystemNoticeBeforeMsgId(m, nextMessage = null) {
  if (!m || m.sender !== 'system') return '';
  const marker = Array.isArray(m.attachments)
    ? m.attachments.find(a => a && typeof a === 'object' && a.type === 'system_notice_order' && a.before_msg_id)
    : null;
  if (marker) return String(marker.before_msg_id);
  if (/查看了监控(?:画面)?/.test((m.content || '').trim()) && crIsAiSender(nextMessage?.sender)) {
    return String(nextMessage.id || '');
  }
  return '';
}

function crIsLegacyCommandSystemNotice(m) {
  if (!m || m.sender !== 'system' || crSystemNoticeAfterMsgId(m)) return false;
  return CR_LEGACY_COMMAND_SYSTEM_NOTICE_RE.test((m.content || '').trim());
}

function crPreviousDisplaySender(msgs, idx) {
  for (let i = idx - 1; i >= 0; i--) {
    const sender = msgs[i]?.sender;
    if (sender && sender !== 'system') return sender;
  }
  return '';
}

function crMessagesForDisplay(msgs) {
  const out = [];
  const pendingById = new Map();
  let pendingLegacyNotices = [];
  const list = msgs || [];
  const indexById = new Map(list.map((m, idx) => [m?.id, idx]));
  const inlinePats = window.AionPat?.collectInlineNotices(list, m => crIsAiSender(m?.sender)) || {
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
    const afterMsgId = crSystemNoticeAfterMsgId(m);
    if (afterMsgId && indexById.has(afterMsgId) && idx < indexById.get(afterMsgId)) {
      if (!pendingById.has(afterMsgId)) pendingById.set(afterMsgId, []);
      pendingById.get(afterMsgId).push(m);
      continue;
    }

    if (crIsLegacyCommandSystemNotice(m) && !crIsAiSender(crPreviousDisplaySender(list, idx))) {
      pendingLegacyNotices.push(m);
      continue;
    }

    if (pendingLegacyNotices.length && !crIsAiSender(m?.sender)) {
      out.push(...pendingLegacyNotices);
      pendingLegacyNotices = [];
    }
    const notices = m?.id ? inlinePats.bySourceId.get(String(m.id)) : null;
    out.push(notices?.length ? {...m, _inlinePatNotices: notices} : m);
    if (crIsAiSender(m?.sender)) appendPendingFor(m.id);
  }
  if (pendingLegacyNotices.length) out.push(...pendingLegacyNotices);
  for (const pending of pendingById.values()) out.push(...pending);
  return out;
}

function crSystemNoticeRowAfterMsgId(row) {
  if (!row?.classList?.contains('system-event-msg')) return false;
  return row.getAttribute('data-after-msg-id') || '';
}

function crMovePrecedingRelatedSystemNoticesAfter(row, msgId) {
  if (!row) return;
  const notices = [];
  let prev = row.previousElementSibling;
  while (prev?.classList?.contains('system-event-msg') && crSystemNoticeRowAfterMsgId(prev) === msgId) {
    notices.unshift(prev);
    prev = prev.previousElementSibling;
  }
  let anchor = row;
  notices.forEach(notice => {
    anchor.insertAdjacentElement('afterend', notice);
    anchor = notice;
  });
}

function crSearchSnippet(content, keyword) {
  const text = String(content || '').replace(/\s+/g, ' ').trim();
  if (!text) return '';
  const lower = text.toLocaleLowerCase();
  const needle = String(keyword || '').toLocaleLowerCase();
  const idx = needle ? lower.indexOf(needle) : -1;
  if (idx < 0) return text.length > 96 ? text.slice(0, 96) + '...' : text;
  const start = Math.max(0, idx - 28);
  const end = Math.min(text.length, idx + keyword.length + 56);
  return `${start > 0 ? '...' : ''}${text.slice(start, end)}${end < text.length ? '...' : ''}`;
}

function crHighlightFirst(text, keyword) {
  const value = String(text || '');
  const needle = String(keyword || '');
  if (!needle) return esc(value);
  const idx = value.toLocaleLowerCase().indexOf(needle.toLocaleLowerCase());
  if (idx < 0) return esc(value);
  return esc(value.slice(0, idx)) + '<mark>' + esc(value.slice(idx, idx + needle.length)) + '</mark>' + esc(value.slice(idx + needle.length));
}

function renderChatSearchResults(items) {
  if (!chatSearchResults) return;
  if (!items.length) {
    chatSearchResults.innerHTML = '<div class="chat-search-meta">没有匹配的消息</div>';
    return;
  }
  chatSearchResults.innerHTML = items.map(m => {
    const snippet = crSearchSnippet(m.content || '', chatSearchKeyword);
    const sender = esc(crName(m.sender || 'user'));
    const time = esc(timeStr(m.created_at));
    return `<button class="chat-search-result" type="button" onclick="jumpToChatSearchResult('${esc(m.id)}')">
      <div class="csr-head"><span>${sender}</span><span>${time}</span></div>
      <div class="csr-snippet">${crHighlightFirst(snippet, chatSearchKeyword)}</div>
    </button>`;
  }).join('');
}

async function runChatSearch(e) {
  e?.preventDefault();
  if (!currentRoom) {
    toast('先选择一个聊天室');
    return;
  }
  const keyword = (chatSearchInput?.value || '').trim();
  chatSearchKeyword = keyword;
  if (!keyword) {
    if (chatSearchMeta) chatSearchMeta.textContent = '输入关键词后回车';
    if (chatSearchResults) chatSearchResults.innerHTML = '';
    return;
  }
  if (chatSearchMeta) chatSearchMeta.textContent = '搜索中...';
  try {
    const result = await api(`/rooms/${currentRoom.id}/messages/search?q=${encodeURIComponent(keyword)}&limit=50`);
    const items = Array.isArray(result?.items) ? result.items : [];
    if (chatSearchMeta) chatSearchMeta.textContent = items.length ? `找到 ${items.length} 条，点击可跳转` : '没有匹配的消息';
    renderChatSearchResults(items);
  } catch (err) {
    console.error('搜索聊天记录失败:', err);
    if (chatSearchMeta) chatSearchMeta.textContent = '搜索失败';
  }
}

let crSearchJumpReqSeq = 0;

async function jumpToChatSearchResult(msgId, expectedRoomId = '') {
  const targetRoomId = expectedRoomId || currentRoom?.id || '';
  if (!currentRoom || !msgId || currentRoom.id !== targetRoomId) return;
  const reqSeq = ++crSearchJumpReqSeq;
  if (typeof crHistoryPager !== 'undefined') crHistoryPager?.setJumping(true);
  try {
    let row = messagesEl.querySelector(crMsgSelector(msgId));
    if (!row) {
      if (chatSearchMeta) chatSearchMeta.textContent = '正在定位...';
      try {
        const result = await api(`/rooms/${encodeURIComponent(targetRoomId)}/messages/around/${encodeURIComponent(msgId)}?before_count=80&after_count=30`);
        if (!currentRoom || currentRoom.id !== targetRoomId || reqSeq !== crSearchJumpReqSeq) {
          return;
        }
        const msgs = Array.isArray(result?.messages) ? result.messages : [];
        if (!result?.ok || !msgs.length) {
          toast('这条消息可能已经被删除');
          return;
        }
        oldestMsgTs = msgs[0]?.created_at || null;
        oldestMsgId = msgs[0]?.id || "";
        newestMsgTs = msgs[msgs.length - 1]?.created_at || null;
        newestMsgId = msgs[msgs.length - 1]?.id || "";
        noMoreMessages = !result.has_more_older;
        loadingOlder = false;
        renderMessages(msgs);
        if (typeof crHistoryPager !== 'undefined') {
          crHistoryPager?.enterHistorySlice({ hasNewer: Boolean(result.has_more_newer) });
        }
        row = messagesEl.querySelector(crMsgSelector(msgId));
      } catch (err) {
        if (!currentRoom || currentRoom.id !== targetRoomId || reqSeq !== crSearchJumpReqSeq) {
          return;
        }
        console.error('定位聊天记录失败:', err);
        toast('定位失败');
        return;
      }
    }
    closeChatSearch();
    await crCenterSearchResult(msgId);
    if (!currentRoom || currentRoom.id !== targetRoomId || reqSeq !== crSearchJumpReqSeq) return;
    row = messagesEl.querySelector(crMsgSelector(msgId));
    row?.classList.add('search-hit');
    setTimeout(() => row?.classList.remove('search-hit'), 1600);
  } finally {
    if (reqSeq === crSearchJumpReqSeq && typeof crHistoryPager !== 'undefined') {
      crHistoryPager?.setJumping(false);
      crHistoryPager?.updateButton();
    }
  }
}

let crSearchJumpToken = 0;

async function crCenterSearchResult(msgId) {
  const token = ++crSearchJumpToken;
  const nextFrame = () => new Promise(resolve => requestAnimationFrame(resolve));
  const center = () => {
    if (token !== crSearchJumpToken) return;
    const row = messagesEl.querySelector(crMsgSelector(msgId));
    if (!row) return;
    const listRect = messagesEl.getBoundingClientRect();
    const rowRect = row.getBoundingClientRect();
    const centeredTop = messagesEl.scrollTop
      + rowRect.top - listRect.top
      - (messagesEl.clientHeight - rowRect.height) / 2;
    messagesEl.scrollTop = Math.max(0, centeredTop);
  };

  // Let the freshly rendered message window settle before the first alignment.
  await nextFrame();
  await nextFrame();
  center();

  const pendingImages = Array.from(messagesEl.querySelectorAll('img:not([complete])'))
    .filter(img => !img.complete);
  const imageLayoutSettled = Promise.all(pendingImages.map(img => new Promise(resolve => {
    img.addEventListener('load', resolve, { once: true });
    img.addEventListener('error', resolve, { once: true });
  })));
  const fontLayoutSettled = document.fonts?.ready || Promise.resolve();

  await Promise.race([
    Promise.all([imageLayoutSettled, fontLayoutSettled]),
    new Promise(resolve => setTimeout(resolve, 700)),
  ]);
  await nextFrame();
  center();
}

if (chatSearchForm) chatSearchForm.addEventListener('submit', runChatSearch);

function renderMessages(msgs) {
  const restoreEditors = window.AIMessageEditor?.preserve(messagesEl);
  const previousScrollTop = messagesEl.scrollTop;
  crRenderedRoomId = currentRoom?.id || null;
  crMessageRevision++;
  crMessagesById = {};
  if (!msgs || !msgs.length) {
    messagesEl.innerHTML = `
      <div class="empty-state">
        <div class="icon">${currentRoom.type === 'connor_1v1' ? '🤖' : '👥'}</div>
        <div>${currentRoom.type === 'connor_1v1' ? `和 ${esc(crName(crDirectPartner()))} 开始私聊吧` : '三人群聊，开始吧'}</div>
      </div>`;
    if (typeof crHistoryPager !== 'undefined') crHistoryPager?.updateButton();
    return;
  }
  msgs.forEach(m => { if (m.id) crMessagesById[m.id] = m; });
  const displayMessages = crMessagesForDisplay(msgs);
  messagesEl.innerHTML = displayMessages.map((m, index) => msgHTML(m, displayMessages[index + 1])).join('');
  if (restoreEditors?.()) messagesEl.scrollTop = previousScrollTop;
  crApplySongGenIndicator();
  if (typeof crHistoryPager !== 'undefined') crHistoryPager?.updateButton();
}

function crMsgMenuHtml(sender, msgId, opts = {}) {
  if (!msgId) return '';
  const copyHtml = `<button onclick="copyChatroomMsg('${msgId}');closeMsgMenus()">复制</button>`;
  // 只有消息本身带 starred 字段时才给星标入口（流式中的消息还没落库）
  const starHtml = opts.starred === undefined ? ''
    : `<button onclick="toggleCrStar('${msgId}');closeMsgMenus()">${opts.starred ? '取消星标' : '⭐ 星标'}</button>`;
  const editHtml = crCanEditAiSender(sender)
    ? `<button onclick="editChatroomAiMsg('${msgId}');closeMsgMenus()">编辑</button>` : '';
  const actionHtml = opts.deleteOnly || sender === 'system'
    ? ''
    : sender === 'user'
    ? `<button onclick="editChatroomMsg('${msgId}');closeMsgMenus()">\u7f16\u8f91</button>`
    : `<button onclick="regenerateChatroomMsg('${msgId}');closeMsgMenus()">\u91cd\u65b0\u751f\u6210</button>`;
  // 分支聊天与回到这里属于 Lumi 的人格实验室，只在她自己的单聊里出现。
  const branchHtml = !opts.deleteOnly && crDirectPartner() === 'connor' && (sender === 'user' || sender === 'connor')
    ? `<button onclick="timeTravelChatroomMsg('${msgId}');closeMsgMenus()">回到这里</button><button onclick="branchChatroomMsg('${msgId}');closeMsgMenus()">分支聊天</button>` : '';
  // 从圆桌进入某位新居民的私聊：收在这位居民消息的“…”菜单里。
  const directHtml = !opts.deleteOnly && currentRoom?.type === 'group' && crIsResident(sender)
    ? `<button onclick="crOpenResidentDirect('${sender}');closeMsgMenus()">私聊</button>` : '';
  return `
    <div class="msg-menu-wrap">
      <button class="msg-menu-btn" onclick="toggleMsgMenu(event)">\u22ef</button>
      <div class="msg-menu-dropdown">
        ${editHtml}
        ${actionHtml}
        ${branchHtml}
        ${directHtml}
        ${copyHtml}
        ${starHtml}
        <button class="danger" onclick="deleteMsg('${msgId}', this)">\u5220\u9664</button>
      </div>
    </div>`;
}

// ── 居民身份展示（与消息菜单放在一起，渲染消息的各处共用） ──
// 新居民的稳定 ID 是规范 UUID；页面只显示名字和头像，样式沿用伴侣那一档（resident 类）。
function crCanEditAiSender(sender) {
  return sender === 'aion' || sender === 'connor' || crIsResident(sender);
}

function crIsResident(sender) {
  return /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(String(sender || ''));
}

function crSenderClass(sender) {
  if (typeof sender === 'string' && sender.startsWith('anon:')) return 'resident anonymous';
  return crIsResident(sender) ? 'resident' : sender;
}

function crSenderAvatar(sender) {
  if (typeof sender === 'string' && sender.startsWith('anon:')) {
    return typeof crAnonymousAvatar === 'function' ? crAnonymousAvatar(sender.slice(5)) : crResidentInitialAvatar(sender.slice(5));
  }
  if (crIsResident(sender)) {
    const skinned = typeof window !== 'undefined' ? window.AionSkin?.getAvatar(sender, '') : '';
    return skinned || crResidentInitialAvatar(sender);
  }
  return (typeof window !== 'undefined' ? window.AionSkin?.getAvatar(sender === 'aion' ? 'aion_group' : (sender === 'connor' ? 'connor' : 'user'), AVATARS[sender] || AVATARS.user) : null) || AVATARS[sender] || AVATARS.user;
}

// 主题里没给这位居民配头像时：用名字的第一个字，底色按居民 ID 固定；换皮肤可以按居民 ID 覆盖。
function crResidentInitialAvatar(sender) {
  const initial = Array.from(String(crName(sender) || '').trim())[0] || '居';
  let hash = 0;
  for (const ch of String(sender)) hash = (hash * 31 + ch.charCodeAt(0)) >>> 0;
  const hue = hash % 360;
  const glyph = initial.replace(/[&<>"']/g, ch => `&#${ch.charCodeAt(0)};`);
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><circle cx="32" cy="32" r="32" fill="hsl(${hue},32%,58%)"/>`
    + `<text x="32" y="42" font-size="28" text-anchor="middle" fill="hsl(${hue},40%,96%)" font-family="sans-serif">${glyph}</text></svg>`;
  return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;
}

// 单聊对象以房间的成员投影为准；没有投影的旧数据按原第二槽处理（与服务端建房默认一致）。
function crDirectPartner(room = currentRoom) {
  if (room?.type !== 'connor_1v1') return '';
  const partner = (room.members || []).find(member => member && member.id !== 'user');
  return partner?.id || 'connor';
}

// 权限边界统一复用后端 resident_runtime.legacy_scene() 投影：
// 含任意新居民的房间（单聊、扩员群聊、纯新居民群聊）统一走 chat 档，不按原两人全权限渲染。
function crRoomAccess(room = currentRoom) {
  if (!room) return 'full';
  if (typeof room.legacy_scene === 'boolean') return room.legacy_scene ? 'full' : 'chat';
  const participants = [...(room.current_speakers || []), ...(room.members || [])];
  return participants.some(member => member && crIsResident(member.id)) ? 'chat' : 'full';
}

// Android 离线聊天副本目前只识别原两人的发送者标识与房型投影；含新居民的房间不写入离线副本，避免离线时认错人。
function crSupportsOfflineCache(room = currentRoom) {
  if (!room || crRoomAccess(room) !== 'full') return false;
  return !(room.members || []).some(member => member && crIsResident(member.id));
}

function crCanRateAiMsg(msg) {
  if (!msg?.id || !currentRoom) return false;
  if (currentRoom.type === 'group') return msg.sender === 'aion' || msg.sender === 'connor';
  if (currentRoom.type === 'connor_1v1') return msg.sender === 'connor';
  return false;
}

function crMsgFeedbackHtml(msg) {
  if (!crCanRateAiMsg(msg)) return '';
  const likeActive = msg.ai_feedback_rating === 'like' ? 'active' : '';
  const dislikeActive = msg.ai_feedback_rating === 'dislike' ? 'active' : '';
  return `<span class="msg-feedback-actions">
    <button class="msg-feedback-btn ${likeActive}" onclick="openCrMsgFeedback(event,'${msg.id}','like')" title="喜欢这条回复">👍</button>
    <button class="msg-feedback-btn ${dislikeActive}" onclick="openCrMsgFeedback(event,'${msg.id}','dislike')" title="不喜欢这条回复">👎</button>
  </span>`;
}

/* ── 消息复制 ── */
async function copyChatroomMsg(msgId) {
  const msg = crMessagesById[msgId];
  if (!msg) return;
  const text = String(msg.content || '').replace(/<meta>[\s\S]*?<\/meta>/g, '').trim();
  try {
    await navigator.clipboard.writeText(text);
    toast('已复制');
  } catch (e) {
    console.error('复制失败:', e);
    toast('复制失败');
  }
}

function branchChatroomMsg(msgId, modalOptions) {
  const msg = crMessagesById[msgId];
  if (!msg || !currentRoom || currentRoom.type !== 'connor_1v1' || crDirectPartner() !== 'connor') return;
  if (!window.PersonaLabController || typeof window.PersonaLabController.openBranchModal !== 'function') {
    toast('分支组件未就绪');
    return;
  }
  window.PersonaLabController.openBranchModal({
    sourceWindowId: currentRoom.id,
    sourceWindowTitle: currentRoom.title || '私聊对话',
    sourceMessageId: msg.id,
    sourceRole: msg.sender === 'connor' ? 'assistant' : 'user',
    sourceContent: String(msg.content || '').replace(/<meta>[\s\S]*?<\/meta>/g, '').trim(),
    sourceCreatedAt: msg.created_at,
  }, modalOptions);
}

function timeTravelChatroomMsg(msgId) {
  branchChatroomMsg(msgId, { defaultTarget: 'time_travel' });
}

async function jumpToChatroomBranchSource(branchMeta) {
  if (!branchMeta || !branchMeta.source_window_id) return;
  if ((!currentRoom || currentRoom.id !== branchMeta.source_window_id) && typeof selectRoom === 'function') {
    await selectRoom(branchMeta.source_window_id);
  }
  if (branchMeta.source_message_id) {
    const el = document.querySelector(`[data-msg-id="${CSS.escape(branchMeta.source_message_id)}"]`);
    if (el) {
      el.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
  }
}

/* ── 星标消息 ── */
async function toggleCrStar(msgId) {
  try {
    await api(`/messages/${encodeURIComponent(msgId)}/star`, { method: 'PATCH' });
    // WebSocket 广播 chatroom_msg_updated 后会自动重渲染当前行
  } catch (e) {
    console.error('星标切换失败:', e);
    toast('星标切换失败');
  }
}

function closeCrStarredPanel() {
  document.getElementById('crStarredModal')?.classList.remove('show');
}

async function openCrStarredPanel() {
  closeSidebar();
  const modal = document.getElementById('crStarredModal');
  const list = document.getElementById('crStarredList');
  if (!modal || !list) return;
  list.innerHTML = '<div class="starred-empty">加载中…</div>';
  modal.classList.add('show');
  if (!currentRoom) {
    list.innerHTML = '<div class="starred-empty">暂无星标消息</div>';
    return;
  }
  try {
    const items = await api(`/rooms/${encodeURIComponent(currentRoom.id)}/starred-messages`);
    renderCrStarredList(items);
  } catch (e) {
    console.error('加载星标失败:', e);
    list.innerHTML = '<div class="starred-empty">加载失败，请重试</div>';
  }
}

function renderCrStarredList(items) {
  const el = document.getElementById('crStarredList');
  if (!el) return;
  if (!items || !items.length) {
    el.innerHTML = '<div class="starred-empty">暂无星标消息</div>';
    return;
  }
  const roomTitle = esc(currentRoom?.title || '聊天室');
  el.innerHTML = items.map(m => {
    const t = m.created_at ? new Date(m.created_at * 1000) : null;
    const timeStr = t ? `${t.getMonth()+1}/${t.getDate()} ${String(t.getHours()).padStart(2,'0')}:${String(t.getMinutes()).padStart(2,'0')}` : '';
    const roleLabel = esc(crName(m.sender || 'user'));
    const rawPreview = String(m.content || '').replace(/<meta>[\s\S]*?<\/meta>/g, '').trim();
    const cleanPreview = (m.sender || 'user') !== 'user' && window.ChatMarginalia?.strip
      ? window.ChatMarginalia.strip(rawPreview)
      : rawPreview;
    const preview = esc(cleanPreview.slice(0, 80));
    const msgId = esc(m.id);
    return `<div class="starred-item" onclick="jumpToCrStarredMsg('${msgId}')">
      <div class="starred-item-header">
        <span class="starred-item-conv">${roomTitle}</span>
        <span style="display:flex;align-items:center;gap:6px">
          <span class="starred-item-time">${timeStr}</span>
          <button class="starred-item-unstar" onclick="event.stopPropagation();unstarFromCrPanel('${msgId}')" title="取消星标">✕</button>
        </span>
      </div>
      <div class="starred-item-role">${roleLabel}</div>
      <div class="starred-item-preview">${preview}</div>
    </div>`;
  }).join('');
}

async function unstarFromCrPanel(msgId) {
  await toggleCrStar(msgId);
  if (!currentRoom) return;
  try {
    const items = await api(`/rooms/${encodeURIComponent(currentRoom.id)}/starred-messages`);
    renderCrStarredList(items);
  } catch (e) {
    console.error('刷新星标列表失败:', e);
  }
}

function jumpToCrStarredMsg(msgId) {
  closeCrStarredPanel();
  const row = document.querySelector(`[data-msg-id="${msgId}"]`);
  if (!row) {
    toast('这条消息不在当前窗口，试试搜索或往上翻');
    return;
  }
  row.scrollIntoView({ behavior: 'smooth', block: 'center' });
  row.classList.add('star-highlight');
  setTimeout(() => row.classList.remove('star-highlight'), 2000);
}

function crMsgSenderLineHtml(sender, name, msgId, msg = null, opts = {}) {
  // 只有消息对象真的带 starred 字段时才算已星标（流式消息没有这个字段）
  const starred = msg && 'starred' in msg ? !!msg.starred : undefined;
  const menuHtml = crMsgMenuHtml(sender, msgId, { deleteOnly: opts.deleteOnly, starred });
  const feedbackHtml = crMsgFeedbackHtml(msg || { id: msgId, sender });
  const reasoningHtml = msgId && msg?.reasoning_content?.trim()
    ? `<button type="button" class="msg-feedback-btn msg-reasoning-btn" onclick="openCrMsgReasoning(event,'${msgId}')" title="查看思考过程" aria-label="查看思考过程">💭</button>`
    : '';
  const timeHtml = msg?.created_at
    ? `<span class="message-time">${esc(timeStr(msg.created_at))}</span>`
    : '';
  const replyFailed = (msg?.attachments || []).some(att => att.type === 'chatroom_reply_failure');
  // 重听只给有音色的原两人；新居民没有开放语音。
  const ttsHtml = opts.tts && (sender === 'aion' || sender === 'connor') && msgId && !replyFailed
    ? `<button class="tts-replay-btn" onclick="crReplayTTS('${msgId}', this)" title="重听语音">🔊</button>`
    : '';
  const memoryHtml = opts.memory && msgId
    ? `<button class="memory-record-hint" onclick="event.stopPropagation();crShowMemoryRecordCard('${msgId}')" title="已记录到记忆库">💡</button>`
    : '';
  const starBadge = starred ? '<span class="msg-star-badge">✨</span>' : '';
  const revealedTag = msg?.revealed_anonymous_alias
    ? `<span class="anon-revealed-tag">曾 ${esc(msg.revealed_anonymous_alias)}</span>`
    : '';
  if (sender !== 'user') {
    return `<div class="sender-line"><span class="sender-label ${crSenderClass(sender)}">${esc(name)}</span>${revealedTag}${reasoningHtml}${timeHtml}${menuHtml}${feedbackHtml}${ttsHtml}${memoryHtml}${starBadge}</div>`;
  }
  return `<div class="sender-line user-line">${menuHtml}${timeHtml}${revealedTag}<span class="sender-label user">${esc(name)}</span>${starBadge}</div>`;
}

function crEnsureMsgMenu(row, sender, msgId) {
  if (!row || !msgId) return;
  const content = row.querySelector('.msg-content');
  if (!content) return;
  const senderLines = Array.from(content.querySelectorAll('.sender-line'));
  if (senderLines.length) {
    const line = senderLines[0];
    if ((sender === 'aion' || sender === 'connor') && !line.querySelector('.tts-replay-btn')) {
      line.insertAdjacentHTML('beforeend', `<button class="tts-replay-btn" onclick="crReplayTTS('${msgId}', this)" title="重听语音">🔊</button>`);
    }
    if (crMemoryRecordMsgIds.has(msgId) && !line.querySelector('.memory-record-hint')) {
      line.insertAdjacentHTML('beforeend', `<button class="memory-record-hint" onclick="event.stopPropagation();crShowMemoryRecordCard('${msgId}')" title="已记录到记忆库">💡</button>`);
    }
    return;
  }
  const name = crName(sender);
  const senderLine = crMsgSenderLineHtml(sender, name, msgId, { id: msgId, sender }, {
    tts: sender === 'aion' || sender === 'connor',
    memory: crMemoryRecordMsgIds.has(msgId),
  });
  if (!senderLine) return;
  const directLabel = Array.from(content.querySelectorAll('.sender-label')).find(Boolean);
  if (directLabel) {
    directLabel.insertAdjacentHTML('beforebegin', senderLine);
    directLabel.remove();
  } else {
    content.insertAdjacentHTML('afterbegin', senderLine);
  }
}

function crBubbleParts(raw, isUser = false) {
  const text = raw || '';
  return window.ChatroomMarkdown?.splitUserBubbleParts
    ? window.ChatroomMarkdown.splitUserBubbleParts(text)
    : text.split(/\n+/).map(part => part.trim()).filter(Boolean);
}

function crMessageContentItems(raw, isUser = false) {
  const items = [];
  const monologueRe = /[\[【]心里嘀咕[：:]\s*([^\]】]+?)[\]】]/g;
  for (const part of crBubbleParts(raw, isUser)) {
    let last = 0;
    let match;
    monologueRe.lastIndex = 0;
    while ((match = monologueRe.exec(part)) !== null) {
      const before = part.slice(last, match.index).trim();
      if (before) items.push({ type: 'bubble', text: before });
      const thought = (match[1] || '').trim();
      if (thought) items.push({ type: 'monologue', text: thought });
      last = monologueRe.lastIndex;
    }
    const tail = part.slice(last).trim();
    if (tail) items.push({ type: 'bubble', text: tail });
  }
  return items;
}

function crMessageContentItemsWithInlinePats(raw, isUser, notices, attachments) {
  if (isUser) {
    return crMessageContentItems(raw, isUser);
  }
  const items = [];
  const parts = window.KitchenCards?.contentParts(raw,notices,attachments)
    || window.AionPat?.interleaveContent(raw,notices) || [{type:'text',text:raw}];
  for (const part of parts) {
    if (part.type === 'kitchen_lookup') items.push(part);
    else if (part.type === 'notice') items.push({type: 'pat_notice', message: part.message});
    else items.push(...crMessageContentItems(part.text, isUser));
  }
  return items;
}

let crProactiveCompanionshipStatus = { aion: false, connor: false };

function crRenderProactiveOrbit() {
  // 主动陪伴只属于原两人：新居民的单聊里不显示 Lumi 的主动状态。
  const visibleActors = currentRoom?.type === 'group'
    ? ['aion', 'connor']
    : (crDirectPartner() === 'connor' ? ['connor'] : []);
  window.ProactiveOrbit?.applyStatus(crProactiveCompanionshipStatus, visibleActors);
}

function crApplyProactiveCompanionshipStatus(data) {
  for (const role of (data?.roles || [])) {
    crProactiveCompanionshipStatus[role.actor] = !!role.active;
  }
  crRenderProactiveOrbit();
}

async function crLoadProactiveCompanionshipStatus() {
  try {
    const res = await fetch('/api/proactive-companionship', { cache: 'no-store' });
    if (res.ok) crApplyProactiveCompanionshipStatus(await res.json());
  } catch (_) {}
}

function crBubbleUnitHtml({ sender, name, avatar, msgId, msg, html, showHeader, includeActions, deleteOnly = false, preBubbleHtml = '' }) {
  const senderLine = showHeader
    ? crMsgSenderLineHtml(sender, name, msgId, msg, {
        tts: includeActions,
        memory: includeActions && crMemoryRecordMsgIds.has(msgId),
        deleteOnly,
      })
    : '';
  const emptyClass = String(html || '').trim() ? '' : ' empty-message';
  return crMessageUnitHtml({
    sender,
    name,
    avatar,
    senderLine,
    contentHtml: `${preBubbleHtml}<div class="bubble">${html}</div>`,
    extraClass: emptyClass,
  });
}

function crMessageUnitHtml({ sender, name, avatar, senderLine, contentHtml, extraClass = '' }) {
  // 拍一拍只对主人与原两人开放；新居民的头像只展示（换皮肤刷新仍按 data-pat-target 找到它）。
  const patAttrs = crIsResident(sender) ? '' : ' role="button" tabindex="0" title="双击拍拍" aria-label="双击拍拍"';
  const avatarHtml = `<div class="msg-avatar-col"><img class="avatar" src="${avatar}" alt="${esc(name)}" data-pat-target="${sender}"${patAttrs} draggable="false"></div>`;
  if (sender === 'user') {
    return `<div class="message-unit ${sender} user-message-unit${extraClass}">
      <div class="message-header user-message-header">
        ${senderLine}
        ${avatarHtml}
      </div>
      <div class="unit-content">${contentHtml}</div>
    </div>`;
  }
  return `<div class="message-unit ${crSenderClass(sender)} ai-message-unit${extraClass}">
    <div class="message-header">
      ${avatarHtml}
      ${senderLine}
    </div>
    <div class="unit-content">${contentHtml}</div>
  </div>`;
}

const CR_MESSAGE_SPECIAL_TOKEN_RE = /(\[\[image:\S+?\]\]|\[转账(?:给[^\uff1a:]+?)?[：:]\s*-?\d+(?:\.\d+)?\s*元\])/g;

function crMarkdownMessageHtml(raw, isUser = false) {
  const text = String(raw || '');
  const renderMarkdown = value => window.ChatroomMarkdown
    ? window.ChatroomMarkdown.render(value, { indentLineBreaks: !isUser })
    : `<p>${isUser ? escWithTransfer(value) : escWithImages(value)}</p>`;
  let html = '';
  let lastIndex = 0;
  let match;
  CR_MESSAGE_SPECIAL_TOKEN_RE.lastIndex = 0;
  while ((match = CR_MESSAGE_SPECIAL_TOKEN_RE.exec(text)) !== null) {
    const before = text.slice(lastIndex, match.index);
    if (before.trim()) html += renderMarkdown(before);
    const token = match[0];
    if (token.startsWith('[[image:')) {
      html += isUser ? renderMarkdown(token) : escWithImages(token);
    } else {
      html += escWithTransfer(token);
    }
    lastIndex = CR_MESSAGE_SPECIAL_TOKEN_RE.lastIndex;
  }
  const tail = text.slice(lastIndex);
  if (tail.trim()) html += renderMarkdown(tail);
  return html;
}

function crRenderMessageItems(items, { sender, name, avatar, msgId, msg, fmt, isUser, marginaliaNote = '' }) {
  const senderLine = crMsgSenderLineHtml(sender, name, msgId, msg, {
    tts: !isUser,
    memory: !isUser && crMemoryRecordMsgIds.has(msgId),
  });
  const contentHtml = items.map(item => item.type === 'kitchen_lookup'
    ? window.KitchenCards.lookupHTML(item.lookup,name)
    : item.type === 'pat_notice'
    ? msgHTML(item.message)
    : item.type === 'monologue'
      ? `<div class="inner-monologue-line">${esc(item.text)}</div>`
      : `<div class="bubble ${isUser ? '' : 'ai-message-content '}markdown-body">${crMarkdownMessageHtml(item.text, isUser)}</div>`
  ).join('');
  const flowHtml = `<div class="message-text-flow ${crSenderClass(sender)}">${contentHtml}</div>`;
  const wrappedFlowHtml = !isUser && marginaliaNote && window.ChatMarginalia?.wrapHtml
    ? window.ChatMarginalia.wrapHtml(flowHtml, marginaliaNote, { msgId, sender })
    : flowHtml;
  return crMessageUnitHtml({
    sender,
    name,
    avatar,
    senderLine,
    contentHtml: wrappedFlowHtml,
  });
}

function crBandVibrationNoteHtml(atts) {
  const note = (Array.isArray(atts) ? atts : []).find(item =>
    item && typeof item === 'object' && item.type === 'band_vibration'
  );
  if (!note) return '';
  const fallback = note.note
    ? `${note.pattern === 'call' ? '手环呼唤：' : '手环轻震：'}${note.note}`
    : (note.pattern === 'call'
      ? '手环震动：紧急呼叫！'
      : '手环震动：轻轻想了你一下');
  return `<div class="band-vibration-line">${esc(note.label || fallback)}</div>`;
}

function crPrivateWhisperNoteHtml(message) {
  const note = (message.attachments || []).find(att => att?.type === 'private_whisper_sent');
  if (!note) return '';
  const path = note.target_type === 'conversation' ? '/chat?conv='
    : note.target_type === 'room' ? '/chatroom?view=lumi&room=' : '';
  if (!path || !note.target_id) return '<div class="private-whisper-note">✉ 已给你发了私聊</div>';
  return `<a class="private-whisper-note" href="${esc(path + encodeURIComponent(note.target_id))}" data-target-type="${esc(note.target_type)}" data-target-id="${esc(note.target_id)}" onclick="crOpenPrivateWhisper(event, this)">✉ 已给你发了私聊 <span aria-hidden="true">›</span></a>`;
}

async function crOpenPrivateWhisper(event, link) {
  event.stopPropagation();
  if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
  try {
    // Group and companion-private rooms share this page. Reopening its cached
    // URL reloads once, then does nothing after switching back to the group.
    if (link.dataset.targetType === 'room') {
      event.preventDefault();
      const roomId = link.dataset.targetId;
      if (!rooms.some(room => room.id === roomId)) {
        rooms = await api('/rooms', { cache: 'no-store' });
      }
      if (!rooms.some(room => room.id === roomId)) {
        toast('对应的私聊窗口已不存在');
        return;
      }
      if (activeTab !== 'connor_1v1') {
        if (window.parent !== window && typeof window.parent.openSubPage === 'function') window.parent.openSubPage(link.getAttribute('href'));
        else location.href = link.href;
      } else await selectRoom(roomId);
      return;
    }
    if (window.parent === window) return; // Main-chat links stay native on standalone pages.
    const parent = window.parent;
    if (link.dataset.targetType === 'conversation'
        && typeof parent.selectConv === 'function' && typeof parent.closeSubPage === 'function') {
      event.preventDefault();
      parent.closeSubPage(true);
      await parent.selectConv(link.dataset.targetId);
    }
  } catch (error) {
    toast('打开私聊失败：' + error.message);
  }
}

async function crRetryImage(event, button) {
  event.stopPropagation();
  const id = button.closest('[data-msg-id]')?.dataset.msgId;
  const room = currentRoom?.id;
  if (!id || !room || button.disabled) return;
  button.disabled = true;
  button.textContent = '重试中…';
  try {
    const result = await api('/rooms/' + encodeURIComponent(room) + '/messages/' + encodeURIComponent(id) + '/retry-image', {
      method: 'POST', body: JSON.stringify({attempt: Number(button.dataset.attempt)}),
    });
    if (!result.accepted && result.message && button.isConnected) crApplyReceivedMessage(result.message);
  } catch (err) {
    toast(err.message || '重试请求未送达');
    if (button.isConnected) { button.disabled = false; button.textContent = '重试'; }
  }
}

function msgHTML(m, nextMessage = null) {
  const sender = m.sender || 'user';
  const pat = window.AionPat?.isPat(m);
  const loungeStatus = window.LoungeVisitUI && window.LoungeVisitUI.isStatusMessage(m);

  // 系统事件消息（点歌、闹钟等）
  if (sender === 'system') {
    const msgId = m.id || '';
    if ((m.attachments || []).some(att => att.type === 'chatroom_reply_failure')) {
      return `<div class="system-event-msg" data-msg-id="${esc(msgId)}" tabindex="0" onclick="this.focus()"><div class="system-notice-text" style="white-space:pre-wrap;user-select:text;-webkit-user-select:text">${esc(m.content || '')}</div>${crMsgMenuHtml('system', msgId)}</div>`;
    }
    const afterMsgId = crSystemNoticeAfterMsgId(m);
    const beforeMsgId = crSystemNoticeBeforeMsgId(m, nextMessage);
    const afterAttr = afterMsgId ? ` data-after-msg-id="${esc(afterMsgId)}"` : '';
    const beforeAttr = beforeMsgId ? ` data-before-msg-id="${esc(beforeMsgId)}"` : '';
    const repairHtml = window.RepairResultCard?.render(m.attachments, m.content);
    if (repairHtml) return `<div class="system-event-msg repair-result-message" data-msg-id="${msgId}" tabindex="0" onclick="this.focus()"${afterAttr}${beforeAttr}>${repairHtml}${crMsgMenuHtml('system', msgId)}</div>`;
    const snapshotHtml = window.MonitorCameraSnapshot
      ? window.MonitorCameraSnapshot.renderMonitorCameraSnapshot(
          m.attachments,
          {
            escapeHtml: esc,
            imageAttrs: imageInteractionAttrs(),
            compact: true,
            summaryText: m.content,
          },
        )
      : '';
    const futureLetterNotice = window.SystemNoticeUI && window.SystemNoticeUI.isFutureLetterNotice?.(m);
    const futureLetterCard = window.SystemNoticeUI && window.SystemNoticeUI.isFutureLetterCard?.(m);
    const contentHtml = window.AionRps?.inviteHTML(m) || (pat ? `<span class="pat-text">${esc(m.content || '')}</span>` : snapshotHtml || (window.SystemNoticeUI
      ? window.SystemNoticeUI.renderSystemNoticeContent(m.content, {escapeHtml: esc, attachments: m.attachments})
      : `<span class="system-event-text">${esc(m.content || '')}</span>`));
    return `<div class="system-event-msg${window.AionRps?.isUserInvite(m) ? ' rps-user-invite' : ''}${pat ? ' pat-notice' : ''}${loungeStatus ? ' lounge-visit-status-line' : ''}${futureLetterNotice ? ' future-letter-notice' : ''}${futureLetterCard ? ' future-letter-notice future-letter-card-notice' : ''}" data-msg-id="${msgId}" tabindex="0" onclick="this.focus()"${afterAttr}${beforeAttr}>
      <div class="system-event-line">
        <span class="system-notice-marker" aria-hidden="true">&gt;</span>
        ${contentHtml}
        ${crMsgMenuHtml('system', msgId)}
      </div>
      ${window.TaobaoCards ? window.TaobaoCards.render(m.attachments, {returnTo: '/chatroom?room=' + encodeURIComponent(m.room_id || currentRoom?.id || '')}) : ''}
    </div>`;
  }

  const isUser = sender === 'user';
  const isAnonSender = typeof sender === 'string' && sender.startsWith('anon:');
  const name = (isUser && m.anonymous && m.anonymous_alias)
    ? `${m.anonymous_alias}（你）`
    : (m.anonymous_alias && isAnonSender ? m.anonymous_alias : crName(sender));
  const avatar = (isUser && m.anonymous && m.anonymous_alias)
    ? (typeof crAnonymousAvatar === 'function' ? crAnonymousAvatar(m.anonymous_alias) : crSenderAvatar(sender))
    : crSenderAvatar(sender);
  const originalRaw = m.content || '';
  const inlineToy = !isUser && window.SystemNoticeUI?.splitInlineToyCommands?.(originalRaw);
  const messageAttachments = crWithWishFallbackAttachments(m);
  const contentForDisplay = crStripWishFulfillmentMarker(inlineToy ? inlineToy.content : originalRaw);
  const rawWithMarginalia = window.XhsShareCard?.displayText?.(contentForDisplay, messageAttachments) ?? contentForDisplay;
  const marginalia = !isUser && window.ChatMarginalia?.extract
    ? window.ChatMarginalia.extract(rawWithMarginalia)
    : { text: rawWithMarginalia, note: '' };
  const raw = marginalia.text;
  const marginaliaNote = marginalia.note;
  const imageRetry = !isUser && messageAttachments.find(a => a?.type === 'chatroom_image_retry');

  // 判断是否为纯语音消息（只有语音附件，content 是转写文本或为空）
  const hasVoiceAtt = messageAttachments.some(a => typeof a === 'object' && a.type === 'voice');
  const isVoiceOnly = hasVoiceAtt && (!raw || messageAttachments.some(a => typeof a === 'object' && a.type === 'voice' && a.transcript === raw));
  const hasWishFulfillmentAtt = messageAttachments.some(a => typeof a === 'object' && a.type === 'wish_fulfillment');
  const hasDateSummaryAtt = messageAttachments.some(a => typeof a === 'object' && a.type === 'date_summary');
  const hasLoungeReportAtt = messageAttachments.some(a => typeof a === 'object' && a.type === 'lounge_visit_report');
  const rendersText = !imageRetry && !isVoiceOnly && !hasDateSummaryAtt && !hasLoungeReportAtt && (!hasWishFulfillmentAtt || !isUser);
  // 专用卡片不渲染正文，但仍需展示随回复保存的拍拍。
  const cardPatHtml = rendersText ? '' : (m._inlinePatNotices || []).map(({message}) => msgHTML(message)).join('');

  // Markdown 负责正文排版；现有 [[image:...]] 与转账卡片仍走专用安全渲染。
  const fmt = isUser ? escWithTransfer : escWithImages;
  // 渲染附件图片、语音和结构化卡片
  const toyHtml = renderToyAttachments(messageAttachments);
  const attHtml = renderAttachments(messageAttachments, { actorName: name });
  const bandVibrationHtml = crBandVibrationNoteHtml(messageAttachments);
  let bubblesHtml = '';
  if (imageRetry) {
    const action = imageRetry.running
      ? '<button class="cr-image-retry" type="button" disabled>重试中…</button>'
      : `<button class="cr-image-retry" type="button" data-attempt="${Number(imageRetry.attempt)}" onclick="crRetryImage(event,this)">重试</button>`;
    bubblesHtml = `<div class="message-stack">${crBubbleUnitHtml({
      sender, name, avatar, msgId: m.id, msg: m, showHeader: true, deleteOnly: true,
      html: `<span class="cr-image-retry-line">${imageRetry.running ? '' : esc(raw)}${action}</span>`,
    })}</div>`;
  } else if (isVoiceOnly) {
    bubblesHtml = `<div class="message-stack">${crBubbleUnitHtml({
      sender, name, avatar, msgId: m.id || '', msg: m,
      html: '',
      showHeader: true,
      includeActions: false,
      deleteOnly: true,
      preBubbleHtml: attHtml,
    })}</div>`;
  } else if (hasLoungeReportAtt) {
    bubblesHtml = `<div class="message-stack">${crBubbleUnitHtml({
      sender, name, avatar, msgId: m.id || '', msg: m,
      html: '',
      showHeader: true,
      includeActions: false,
      deleteOnly: true,
      preBubbleHtml: attHtml,
    })}</div>`;
  } else if (rendersText) {
    const items = crMessageContentItemsWithInlinePats(raw, isUser, m._inlinePatNotices, messageAttachments);
    bubblesHtml = (items.length || marginaliaNote)
      ? `<div class="message-stack">${crRenderMessageItems(items, { sender, name, avatar, msgId: m.id || '', msg: m, fmt, isUser, marginaliaNote })}</div>`
      : `<div class="message-stack">${crBubbleUnitHtml({
          sender, name, avatar, msgId: m.id || '', msg: m,
          html: '',
          showHeader: true,
          includeActions: true,
        })}</div>`;
  }

  const msgId = m.id || '';

  return `
    <div class="message-row ${crSenderClass(sender)}" data-msg-id="${msgId}" tabindex="0" onclick="MessageRowFocus.focusRowFromClick(event, this)">
      <div class="msg-body">
        <div class="msg-content">
          ${hasWishFulfillmentAtt || hasDateSummaryAtt ? attHtml : ''}
          ${bubblesHtml}
          ${toyHtml}
          ${hasWishFulfillmentAtt || hasDateSummaryAtt || hasLoungeReportAtt || isVoiceOnly ? '' : attHtml}
          ${cardPatHtml}
          ${bandVibrationHtml}
          ${crPrivateWhisperNoteHtml(m)}
          ${inlineToy?.noticeHtml ? `<div class="system-notice">${inlineToy.noticeHtml}</div>` : ''}
        </div>
      </div>
    </div>`;
}

let crMsgFeedbackPopover = null;
let crMsgReasoningPopover = null;

function closeCrMsgReasoningPopover() {
  if (crMsgReasoningPopover) {
    crMsgReasoningPopover.remove();
    crMsgReasoningPopover = null;
  }
}

function openCrMsgReasoning(ev, msgId) {
  ev?.stopPropagation?.();
  closeCrMsgFeedbackPopover();
  closeCrMsgReasoningPopover();
  const reasoning = crMessagesById[msgId]?.reasoning_content || '';
  if (!reasoning.trim()) return;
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
  crMsgReasoningPopover = pop;
  const trigger = ev?.currentTarget;
  const rect = trigger?.getBoundingClientRect?.();
  const messageRect = trigger?.closest?.('.message-row')?.getBoundingClientRect?.() || rect;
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

function closeCrMsgFeedbackPopover() {
  if (crMsgFeedbackPopover) {
    crMsgFeedbackPopover.remove();
    crMsgFeedbackPopover = null;
  }
}

function openCrMsgFeedback(ev, msgId, rating) {
  ev?.stopPropagation?.();
  closeMsgMenus();
  closeCrMsgFeedbackPopover();
  const msg = crMessagesById[msgId] || {};
  const label = rating === 'like' ? '喜欢的原因' : '不喜欢的原因';
  const existing = msg.ai_feedback_rating === rating ? (msg.ai_feedback_reason || '') : '';
  const pop = document.createElement('div');
  pop.className = 'msg-feedback-popover';
  pop.innerHTML = `
    <div class="msg-feedback-title">${label}</div>
    <textarea id="crMsgFeedbackReason" rows="3" maxlength="600" placeholder="写一点具体原因，之后复盘会用到">${esc(existing)}</textarea>
    <div class="msg-feedback-footer">
      <button type="button" class="msg-feedback-cancel" onclick="closeCrMsgFeedbackPopover()">取消</button>
      <button type="button" class="msg-feedback-submit" onclick="submitCrMsgFeedback('${msgId}','${rating}')">确认</button>
    </div>`;
  document.body.appendChild(pop);
  crMsgFeedbackPopover = pop;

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

async function submitCrMsgFeedback(msgId, rating) {
  const reason = document.getElementById('crMsgFeedbackReason')?.value.trim() || '';
  if (!reason) {
    toast('先写一点原因');
    return;
  }
  try {
    const res = await api(`/messages/${encodeURIComponent(msgId)}/feedback`, {
      method: 'PATCH',
      body: JSON.stringify({ rating, reason }),
    });
    if (res.detail || res.error) {
      toast(res.detail || res.error || '反馈保存失败');
      return;
    }
    closeCrMsgFeedbackPopover();
    toast('反馈已记录');
  } catch (e) {
    console.error('反馈保存失败:', e);
    toast('反馈保存失败');
  }
}

/* ── 消息菜单 ── */
function toggleMsgMenu(e) {
  e.stopPropagation();
  const dropdown = e.currentTarget.nextElementSibling;
  // 关闭所有其他下拉
  document.querySelectorAll('.msg-menu-dropdown.show').forEach(d => { if (d !== dropdown) d.classList.remove('show'); });
  dropdown.classList.toggle('show');
}

function closeMsgMenus() {
  document.querySelectorAll('.msg-menu-dropdown.show').forEach(d => d.classList.remove('show'));
}

async function deleteMsg(msgId, btnEl) {
  try {
    await fetch(`${API}/messages/${msgId}`, { method: 'DELETE' });
    crMessageRevision++;
    delete crMessagesById[msgId];
    const row = document.querySelector(`[data-msg-id="${msgId}"]`);
    if (row) row.remove();
  } catch (e) { console.error('删除失败', e); }
}

function removeRowsAfter(row, includeSelf = false) {
  if (!row) return;
  crMessageRevision++;
  let n = includeSelf ? row : row.nextElementSibling;
  while (n) {
    const next = n.nextElementSibling;
    const id = n.getAttribute?.('data-msg-id');
    if (id) delete crMessagesById[id];
    n.remove();
    n = next;
  }
  if (typeof crHistoryPager !== 'undefined') crHistoryPager?.resetToLatest();
}

function crShowGenerationStop() {
  sendBtn.disabled = false;
  sendBtn.textContent = '■';
  sendBtn.classList.add('stop-mode');
  sendBtn.title = '停止本次回复';
  sendBtn.setAttribute('aria-label', '停止本次回复');
}

function crShowGenerationSend() {
  if (_crControl.active || _crControl.retryStop) { crShowGenerationStop(); return; }
  sendBtn.disabled = false;
  sendBtn.textContent = '➤';
  sendBtn.classList.remove('stop-mode');
  sendBtn.title = '发送';
  sendBtn.setAttribute('aria-label', '发送');
}

const _crControl = new ChatGenerationControl({
  surface: 'chatroom',
  baseUrl: id => `${API}/rooms/${encodeURIComponent(id)}`,
  onStart: crShowGenerationStop,
  onPreparing(sender, generation) {
    const old = document.getElementById('chatroomReplyPreparation');
    if (sender === null) {
      if (old?.dataset.generationId === generation?.id) old.remove();
      return;
    }
    if (currentRoom?.id !== generation.target) return;
    const node = old || document.createElement('div');
    node.id = 'chatroomReplyPreparation';
    node.className = 'reply-preparation';
    node.dataset.generationId = generation.id;
    node.setAttribute('role', 'status');
    node.textContent = sender ? `${crName(sender)} 正在准备回复…`
      : (currentRoom.type === 'group' && chatroomReplyOrder === 'manual' ? '正在发送…' : '正在准备回复…');
    messagesEl.after(node);
  },
  onStop(generation) {
    generation.messageIds.forEach(crSuppressTTSMsg);
    crStopTTS();
    isSending = false;
    isAiChatting = false;
    isReplyOnce = false;
    endStreamingBubble();
    pendingStreamSender = null;
    pendingStreamId = null;
    messagesEl.querySelectorAll('.typing-indicator').forEach(el => el.remove());
    removeAiChatStatus();
    crDismissSongGenIndicator();
    if (aiChatBtn) { aiChatBtn.disabled = false; aiChatBtn.textContent = '💬 让他们聊'; }
    if (replyAionBtn) replyAionBtn.disabled = false;
    if (replyConnorBtn) replyConnorBtn.disabled = false;
    updateHeaderActions();
    crShowGenerationStop();
  },
  onFinish: crShowGenerationSend,
  onReconcile(generation, result) {
    const ids = result.message_ids || [];
    ids.forEach(crSuppressTTSMsg);
    if (_ttsEngine.playOrder.some(id => ids.includes(id))) crStopTTS();
    if (currentRoom?.id !== generation.target) return;
    for (const msg of result.messages || []) {
      crMessagesById[msg.id] = msg;
      const row = document.getElementById(`streaming-${msg.id}`) || messagesEl.querySelector(`[data-msg-id="${msg.id}"]`);
      if (row) {
        crPaintMessageRow(msg, row);
      } else appendMessage(msg);
    }
  },
  onError(message) { if (!_crControl.active) crShowGenerationStop(); toast(message); },
});

// Capture the button before the composer submit handler; it also covers followups.
sendBtn.addEventListener('click', event => {
  if (_crControl.active || _crControl.retryStop) {
    event.preventDefault();
    event.stopImmediatePropagation();
    _crControl.stop();
  }
}, true);

async function consumeChatroomSSE(resp) {
  const generation = resp.chatGeneration;
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  try { while (true) {
    let timer;
    let result;
    try {
      result = await Promise.race([
        reader.read(),
        new Promise((_, reject) => {
          timer = setTimeout(() => reject(new Error('连接等待超时（超过 330 秒未收到进展）')), 330000);
        }),
      ]);
    } finally { clearTimeout(timer); }
    const { done, value } = result;
    if (done) {
      if (pendingStreamSender || streamingBubble) {
        crHandleReplyFailure({ content: '回复连接已结束，但未收到完整回复。已保留收到的内容，可编辑上一条消息重试。' });
      }
      break;
    }
    buffer += decoder.decode(value, { stream: true });
    const lines = buffer.split('\n');
    buffer = lines.pop();
    for (const line of lines) {
      if (!line.startsWith('data: ')) continue;
      let data;
      try { data = JSON.parse(line.slice(6)); } catch { continue; }
      if (_crControl.accepts(data, generation)) handleSSE(data);
    }
  } } catch (error) {
    if (!generation?.stopped && error.name !== 'AbortError') {
      crHandleReplyFailure({ content: `本次回复接收失败：${error.message || error}` });
      // Stop waiting on the broken connection. Editing/resending explicitly
      // stops the owned backend request before starting a new one.
      reader.cancel().catch(() => {});
    }
    throw error;
  }
}

function crCanEditMessage() {
  return !(isSending || isAiChatting) || !!_crControl.active?.replyFailed;
}

function editChatroomAiMsg(msgId) {
  closeMsgMenus();
  const msg = crMessagesById[msgId];
  if (!msg || !crCanEditAiSender(msg.sender)) return;
  if (isSending || isAiChatting) { toast('请等当前回复结束，或先停止回复后再编辑'); return; }
  const roomId = currentRoom.id;
  const row = messagesEl.querySelector(`[data-msg-id="${msgId}"]`);
  window.AIMessageEditor.open(row, row?.querySelector('.msg-content'), msg.content,
    async content => {
      if (isSending || isAiChatting) throw new Error('请先等当前回复结束再保存');
      const result = await api(`/messages/${encodeURIComponent(msgId)}`, {
        method: 'PUT', body: JSON.stringify({ content }),
      });
      return result.message;
    },
    updated => {
      if (currentRoom?.id !== roomId || !crMessagesById[msgId]) return;
      if (updated) { crMessagesById[msgId] = updated; crMessageRevision++; }
      if (row?.isConnected) crPaintMessageRow(crMessagesById[msgId], row);
    });
}

function editChatroomMsg(msgId) {
  const msg = crMessagesById[msgId];
  if (!msg || msg.sender !== 'user' || !crCanEditMessage()) return;
  const row = document.querySelector(`[data-msg-id="${msgId}"]`);
  const bubble = row?.querySelector('.bubble');
  if (!bubble) return;
  row.classList.add('editing');
  bubble.innerHTML = `
    <textarea class="edit-textarea" id="edit_${msgId}"></textarea>
    <div class="edit-actions">
      <button class="edit-cancel" onclick="cancelChatroomEdit()">取消</button>
      <button class="edit-save" onclick="saveChatroomEdit('${msgId}')">确认</button>
    </div>`;
  const ta = document.getElementById(`edit_${msgId}`);
  ta.value = msg.content || '';
  ta.dataset.original = ta.value;
  if (currentRoom?.steward) bubble.querySelector('.edit-save').textContent = '保存修改';
  ta.style.height = 'auto';
  ta.style.height = Math.min(ta.scrollHeight, 160) + 'px';
  ta.oninput = function() {
    this.style.height = 'auto';
    this.style.height = Math.min(this.scrollHeight, 160) + 'px';
  };
  ta.focus();
}

function cancelChatroomEdit() {
  loadMessages();
}

async function saveChatroomEdit(msgId) {
  if (!currentRoom?.steward && !crRequireModels()) return;
  const ta = document.getElementById(`edit_${msgId}`);
  const msg = crMessagesById[msgId];
  if (!ta || ta.disabled || !msg || !crCanEditMessage()) return;
  const content = ta.value.trim();
  if (!content) { toast('内容不能为空'); return; }
  ta.disabled = true;
  if (currentRoom?.steward) {
    const roomId = currentRoom.id;
    try {
      const result = await api(`/messages/${encodeURIComponent(msgId)}`, {
        method: 'PUT', body: JSON.stringify({ content, original: ta.dataset.original }),
      });
      if (currentRoom?.id !== roomId) return;
      crMessagesById[msgId] = result.message;
      crMessageRevision++;
      const row = messagesEl.querySelector(`[data-msg-id="${msgId}"]`);
      if (row) crPaintMessageRow(result.message, row);
      toast(result.notice || '已修改');
    } catch (err) {
      ta.disabled = false;
      toast(err.message);
    }
    return;
  }

  if (_crControl.active || _crControl.retryStop) {
    await _crControl.stop();
    if (_crControl.active || _crControl.retryStop) {
      ta.disabled = false;
      toast('上一轮还在停止，请稍后再次确认重发');
      return;
    }
  }

  const generation = _crControl.begin(currentRoom.id);
  isSending = true;
  crShowGenerationStop();
  msg.content = content;
  const row = document.querySelector(`[data-msg-id="${msgId}"]`);
  removeRowsAfter(row, false);
  if (row) {
    const div = document.createElement('div');
    div.innerHTML = msgHTML(msg);
    row.replaceWith(div.firstElementChild);
  }

  try {
    const resp = await _crControl.fetch(generation, `${API}/messages/${msgId}/edit-resend`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        content,
        model: chatroomModel,
        connor_model: chatroomConnorModel,
        tts_enabled: crTtsEnabled,
        tts_aion_voice: crTtsAionVoice,
        tts_connor_voice: crTtsConnorVoice,
        whisper_mode: crWhisperMode,
      }),
    });
    if (resp.ok) window.AionRps?.refresh();
    await consumeChatroomSSE(resp);
  } catch (err) {
    if (generation.stopped || err.name === 'AbortError') return;
    toast('编辑重发失败: ' + err.message);
    await loadMessages();
  } finally {
    if (_crControl.isCurrent(generation)) {
      isSending = false;
      crShowGenerationSend();
      endStreamingBubble();
      crRefocusComposerAfterSend();
      _crControl.finish(generation);
    }
  }
}

async function regenerateChatroomMsg(msgId) {
  if (!crRequireModels()) return;
  const msg = crMessagesById[msgId];
  if (!msg || !crIsAiSender(msg.sender) || !crCanEditMessage()) return;
  if (_crControl.active || _crControl.retryStop) {
    await _crControl.stop();
    if (_crControl.active || _crControl.retryStop) {
      toast('上一轮还在停止，请稍后再次重新生成');
      return;
    }
  }
  const generation = _crControl.begin(currentRoom.id);
  isSending = true;
  crShowGenerationStop();
  const row = document.querySelector(`[data-msg-id="${msgId}"]`);
  removeRowsAfter(row, true);
  try {
    const resp = await _crControl.fetch(generation, `${API}/messages/${msgId}/regenerate`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        model: chatroomModel,
        connor_model: chatroomConnorModel,
        tts_enabled: crTtsEnabled,
        tts_aion_voice: crTtsAionVoice,
        tts_connor_voice: crTtsConnorVoice,
        whisper_mode: crWhisperMode,
      }),
    });
    await consumeChatroomSSE(resp);
  } catch (err) {
    if (generation.stopped || err.name === 'AbortError') return;
    toast('重新生成失败: ' + err.message);
    await loadMessages();
  } finally {
    if (_crControl.isCurrent(generation)) {
      isSending = false;
      crShowGenerationSend();
      endStreamingBubble();
      _crControl.finish(generation);
    }
  }
}

// 点击空白处关闭下拉菜单
document.addEventListener('click', (e) => {
  if (e.target?.closest?.('.msg-feedback-popover, .msg-reasoning-popover, .msg-feedback-btn')) return;
  closeCrMsgFeedbackPopover();
  closeCrMsgReasoningPopover();
  document.querySelectorAll('.msg-menu-dropdown.show').forEach(d => d.classList.remove('show'));
});

function crPaintMessageRow(m, replacing = null) {
  const patUI = window.AionPat;
  const notices = crIsAiSender(m.sender)
    ? patUI?.collectInlineNotices(Object.values(crMessagesById), source => source.id === m.id).bySourceId.get(String(m.id))
    : null;
  const div = document.createElement('div');
  div.innerHTML = msgHTML(notices?.length ? {...m, _inlinePatNotices: notices} : m);
  const row = div.firstElementChild;
  if (replacing) replacing.replaceWith(row);
  else messagesEl.appendChild(row);

  for (const {message} of notices || []) {
    // 只清掉此前单独显示的拍拍，不碰新行里已经嵌入的副本。
    messagesEl.querySelector(`:scope > ${crMsgSelector(message.id)}`)?.remove();
  }
  // SSE 和 WS 谁先到不固定；如果是拍拍后到，只补画它对应的已定稿回复。
  const order = m.sender === 'system' ? patUI?.inlineOrder(m) : null;
  if (order) {
    const source = crMessagesById[order.sourceId];
    const sourceRow = messagesEl.querySelector(`:scope > .message-row${crMsgSelector(order.sourceId)}`);
    if (sourceRow && crIsAiSender(source?.sender) && !sourceRow.classList.contains('ai-text-editing')) {
      crPaintMessageRow(source, sourceRow);
      crRenderMusicCards(source.id);
    }
  }
  return row;
}

function appendMessage(m) {
  window.AionRps?.onInvite(m);
  crMessageRevision++;
  if (m?.id) crMessagesById[m.id] = m;
  // 移除空状态
  const empty = messagesEl.querySelector('.empty-state');
  if (empty) empty.remove();
  // 移除 typing 指示器
  const typing = messagesEl.querySelector('.typing-indicator');
  if (typing && !window.AionPat?.isPat(m)) typing.remove();

  const row = crPaintMessageRow(m);
  if (m?.id === crSongGenMsgId) crApplySongGenIndicator();
  if (crHasGeneratedSongAttachment(m)) crDismissSongGenIndicator({ room_id: m.room_id });
  if (crIsAiSender(m?.sender)) crMovePrecedingRelatedSystemNoticesAfter(row, m.id || '');
  if (m?.id && crMemoryRecordMsgIds.has(m.id)) crApplyMemoryHint(m.id);
  scrollToBottom(m.sender === 'user');
  return row;
}

function reconcileLocalUserEcho(msg) {
  if (!msg || msg.sender !== 'user') return false;
  crMessageRevision++;
  if (msg.id) crMessagesById[msg.id] = msg;
  const localRow = messagesEl.querySelector('.message-row.user[data-local-echo="1"]');
  if (!localRow) return false;

  const div = document.createElement('div');
  div.innerHTML = msgHTML(msg);
  localRow.replaceWith(div.firstElementChild);
  return true;
}

function appendTyping(who) {
  const existing = messagesEl.querySelector('.typing-indicator');
  if (existing) existing.remove();
  const div = document.createElement('div');
  div.className = 'typing-indicator';
  div.textContent = `${who} 回复中...`;
  messagesEl.appendChild(div);
  scrollToBottom();
}

function updateTypingStatus(who, statusText, lookup) {
  if (lookup) {
    if (!streamingBubble) {
      startStreamingBubble(lookup.actor,pendingStreamId || crSseMessageIds[lookup.actor]);
      pendingStreamSender = null;
      pendingStreamId = null;
    }
    streamingLookup = lookup;
    renderStreamingLookup();
    scrollToBottom();
    return;
  }
  if (streamingLookup) return;
  if (!messagesEl.querySelector('.typing-indicator')) appendTyping(who);
  messagesEl.querySelector('.typing-indicator').textContent =
    statusText.startsWith(who) ? statusText : `${who} ${statusText}`;
}

function appendAiChatStatus(text) {
  const existing = messagesEl.querySelector('.ai-chat-status');
  if (existing) existing.remove();
  const div = document.createElement('div');
  div.className = 'ai-chat-status';
  div.textContent = text;
  messagesEl.appendChild(div);
  scrollToBottom();
}

function removeAiChatStatus() {
  const existing = messagesEl.querySelector('.ai-chat-status');
  if (existing) existing.remove();
}

let crSongGenRoomId = null;
let crSongGenMsgId = null;
let crSongGenSafetyTimer = null;

function crHasGeneratedSongAttachment(msg) {
  return Array.isArray(msg?.attachments) && msg.attachments.some(item => item && typeof item === 'object' && item.type === 'generated_song');
}

function crSongGenIndicatorHtml() {
  return `歌曲谱写中....<span class="sg-dots"><span></span><span></span><span></span></span>`;
}

function crDismissSongGenIndicator(data = null) {
  const roomId = data?.room_id || crSongGenRoomId;
  if (crSongGenRoomId && roomId && roomId !== crSongGenRoomId) return;
  crSongGenRoomId = null;
  crSongGenMsgId = null;
  if (crSongGenSafetyTimer) {
    clearTimeout(crSongGenSafetyTimer);
    crSongGenSafetyTimer = null;
  }
  const el = document.getElementById('cr_song_gen_loading');
  if (el) el.remove();
}

function crApplySongGenIndicator() {
  if (!currentRoom || !crSongGenRoomId || currentRoom.id !== crSongGenRoomId || !crSongGenMsgId) return;
  const row = messagesEl.querySelector(crMsgSelector(crSongGenMsgId));
  if (!row || row.querySelector('.song-gen-indicator')) return;
  const indicator = document.createElement('div');
  indicator.className = 'song-gen-indicator';
  indicator.id = 'cr_song_gen_loading';
  indicator.innerHTML = crSongGenIndicatorHtml();
  const msgContent = row.querySelector('.msg-content');
  (msgContent || row).appendChild(indicator);
  scrollToBottom();
}

function crHandleSongGenStart(data) {
  if (!data?.room_id) return;
  crDismissSongGenIndicator();
  crSongGenRoomId = data.room_id;
  crSongGenMsgId = data.msg_id || null;
  crApplySongGenIndicator();
  crSongGenSafetyTimer = setTimeout(() => crDismissSongGenIndicator({ room_id: data.room_id }), 300000);
}

// ── 流式消息累积 ──
let streamingBubble = null;
let streamingText = '';
let streamingLookup = null;
let pendingStreamSender = null;
let pendingStreamId = null;

function startStreamingBubble(sender, id) {
  streamingText = '';
  streamingLookup = null;
  const name = crName(sender);
  const avatar = crSenderAvatar(sender);
  const liveContentClass = sender === 'user' ? 'bubble markdown-body' : 'bubble ai-message-content markdown-body';
  const createdAt = Date.now() / 1000;
  const senderLine = crMsgSenderLineHtml(sender, name, id, { id, sender, created_at: createdAt }, { tts: false });

  // 移除 typing
  const typing = messagesEl.querySelector('.typing-indicator');
  if (typing) typing.remove();

  const row = document.createElement('div');
  row.className = `message-row ${crSenderClass(sender)}`;
  // 新居民的行只有 resident 样式类：收尾时靠这里认回是谁在说。
  if (crIsResident(sender) && row.dataset) row.dataset.sender = sender;
  row.id = `streaming-${id}`;
  const liveMessageUnit = crMessageUnitHtml({
    sender,
    name,
    avatar,
    senderLine,
    contentHtml: `<div class="message-live-content ${liveContentClass}"></div>`,
  });
  row.innerHTML = `
    <div class="msg-body">
      <div class="msg-content">
        <div class="message-stack">
          ${liveMessageUnit}
        </div>
      </div>
    </div>`;
  messagesEl.appendChild(row);
  streamingBubble = row.querySelector('.message-live-content');
  scrollToBottom();
}

function crStripScheduleCommands(text) {
  return window.ScheduleCommandFilter
    ? window.ScheduleCommandFilter.stripScheduleCommands(text)
    : text;
}

function crStripStreamingDisplay(text) {
  const stripped = crStripScheduleCommands(text);
  return window.ChatMarginalia?.stripStreaming
    ? window.ChatMarginalia.stripStreaming(stripped)
    : stripped;
}

function feedStreamingChunk(text) {
  if (!streamingBubble) return;
  messagesEl.querySelector('.typing-indicator')?.remove();
  streamingText += text;
  if (streamingLookup) renderStreamingLookup();
  else streamingBubble.textContent = crStripStreamingDisplay(streamingText);
  scrollToBottom();
}

function renderStreamingLookup() {
  if (!streamingBubble) return;
  const parts = window.KitchenCards.contentParts(crStripStreamingDisplay(streamingText),[],[streamingLookup]);
  streamingBubble.innerHTML = parts.map(part => part.type === 'kitchen_lookup'
    ? window.KitchenCards.lookupHTML(part.lookup,crName(part.lookup.actor))
    : `<span style="white-space:pre-wrap">${esc(part.text)}</span>`).join('');
}

function resetStreamingBubble(sender) {
  const streamRow = streamingBubble ? streamingBubble.closest('.message-row') : null;
  const streamId = streamRow?.id?.startsWith('streaming-')
    ? streamRow.id.replace('streaming-', '')
    : pendingStreamId;
  if (streamRow) streamRow.remove();
  streamingBubble = null;
  streamingText = '';
  streamingLookup = null;
  pendingStreamSender = sender;
  pendingStreamId = streamId;
  appendTyping(crName(sender));
}

function discardStreamingBubble() {
  streamingLookup = null;
  messagesEl.querySelector('.typing-indicator')?.remove();
  const streamRow = streamingBubble ? streamingBubble.closest('.message-row') : null;
  if (streamRow) streamRow.remove();
  streamingBubble = null;
  streamingText = '';
  crMessageRevision++;
}

function endStreamingBubble(messageOrAttachments) {
  const lookup = streamingLookup;
  streamingLookup = null;
  messagesEl.querySelector('.typing-indicator')?.remove();
  crMessageRevision++;
  // 先获取流式行的引用（后面 replaceChild 可能破坏 streamingBubble 的 DOM 位置）
  const streamRow = streamingBubble ? streamingBubble.closest('.message-row') : null;
  const finalMsg = messageOrAttachments && !Array.isArray(messageOrAttachments) ? messageOrAttachments : null;
  const attachments = finalMsg ? finalMsg.attachments : [
    ...(messageOrAttachments || []),
    ...(lookup ? [{...lookup,status:'stopped'}] : []),
  ];

  if (finalMsg?.id) crMessagesById[finalMsg.id] = finalMsg;
  // A whisper-only reply has no public chunks to create a streaming row.
  if (finalMsg?.id && !streamRow) {
    if (!messagesEl.querySelector(`[data-msg-id="${finalMsg.id}"]`)) appendMessage(finalMsg);
    streamingBubble = null;
    streamingText = '';
    return;
  }
  if (finalMsg?.id && streamRow) {
    const renderedRow = crPaintMessageRow(finalMsg, streamRow);
    if (crIsAiSender(finalMsg.sender)) crMovePrecedingRelatedSystemNoticesAfter(renderedRow, finalMsg.id || '');
    if (crMemoryRecordMsgIds.has(finalMsg.id)) crApplyMemoryHint(finalMsg.id);
    crShowToyCapsule(finalMsg.id, crToyCommandsFromAttachments(finalMsg.attachments));
    streamingBubble = null;
    streamingText = '';
    return;
  }

  // 流结束后一次性排版 Markdown，避免未闭合标记在流式阶段闪烁。
  if (streamingBubble && (streamingText || lookup)) {
    const sender = crStreamRowSender(streamRow);
    const name = crName(sender);
    const avatar = crSenderAvatar(sender);
    const msgId = streamRow?.id?.startsWith('streaming-') ? streamRow.id.replace('streaming-', '') : '';
    const stack = streamingBubble.closest('.message-stack') || streamingBubble.closest('.msg-content');
    const isUser = sender === 'user';
    const marginalia = !isUser && window.ChatMarginalia?.extract
      ? window.ChatMarginalia.extract(streamingText)
      : { text: streamingText, note: '' };
    const items = crMessageContentItemsWithInlinePats(marginalia.text, isUser, [], attachments);
    if (stack) {
      stack.innerHTML = crRenderMessageItems(items, {
        sender, name, avatar, msgId,
        msg: { id: msgId, sender },
        fmt: isUser ? escWithTransfer : escWithImages,
        isUser,
        marginaliaNote: marginalia.note,
      });
      const attHtml = renderAttachments(attachments);
      if (attHtml) stack.insertAdjacentHTML('afterend', attHtml);
    }
  }
  // 为流式气泡添加 TTS 重听按钮 + data-msg-id
  if (streamRow && streamRow.id && streamRow.id.startsWith('streaming-')) {
    const msgId = streamRow.id.replace('streaming-', '');
    streamRow.setAttribute('data-msg-id', msgId);
    const sender = crStreamRowSender(streamRow);
    crEnsureMsgMenu(streamRow, sender, msgId);
    if (crMemoryRecordMsgIds.has(msgId)) crApplyMemoryHint(msgId);
    crShowToyCapsule(msgId, crToyCommandsFromAttachments(attachments));
  }
  streamingBubble = null;
  streamingText = '';
}

// 流式行是谁在说：新居民记在 data-sender（样式类只有 resident），原两人与主人按样式类认。
function crStreamRowSender(row) {
  return row?.dataset?.sender || (row?.classList.contains('connor') ? 'connor' : (row?.classList.contains('aion') ? 'aion' : 'user'));
}

// ── [MEMORY] 记忆录入提示 ──
const crMemoryRecordMsgIds = new Set();
const crMemoryRecordContent = {};

function crShowMemoryRecordHint(msgId, content) {
  if (!msgId) return;
  crMemoryRecordMsgIds.add(msgId);
  if (content) {
    crMemoryRecordContent[msgId] = crMemoryRecordContent[msgId]
      ? `${crMemoryRecordContent[msgId]}\n${content}`
      : content;
  }
  crApplyMemoryHint(msgId);
}

function crApplyMemoryHint(msgId) {
  const row = document.getElementById(`streaming-${msgId}`) || document.querySelector(`[data-msg-id="${msgId}"]`);
  if (!row) return;
  const line = row.querySelector('.sender-line');
  if (!line || line.querySelector('.memory-record-hint')) return;
  const hint = document.createElement('button');
  hint.type = 'button';
  hint.className = 'memory-record-hint';
  hint.textContent = '💡';
  hint.title = '已记录到记忆库';
  hint.onclick = (e) => {
    e.stopPropagation();
    crShowMemoryRecordCard(msgId);
  };
  line.appendChild(hint);
}

function crShowMemoryRecordCard(msgId) {
  const content = crMemoryRecordContent[msgId];
  if (!content) return;
  const overlay = document.createElement('div');
  overlay.className = 'mr-card-overlay';
  overlay.onclick = (e) => { if (e.target === overlay) overlay.remove(); };
  overlay.innerHTML = `<div class="mr-card-popup">
    <div class="mr-card-label">-- 已记录到记忆库 --</div>
    <button class="mr-card-close" onclick="this.closest('.mr-card-overlay').remove()">x</button>
    <div class="mr-card-text">${esc(content)}</div>
  </div>`;
  document.body.appendChild(overlay);
}

// ══════════════════════════════════════════════════
//  发送消息
// ══════════════════════════════════════════════════

composer.addEventListener('submit', async (e) => {
  e.preventDefault();
  if (_crControl.active) { _crControl.stop(); return; }
  if (!crRecordOnly() && !crRequireModels()) return;
  const rpsRoundId = window.AionRps?.pendingRoundId() || '';
  const text = inputEl.value.trim() || (rpsRoundId ? '来猜拳吧' : '');
  if (pendingAttachments.some(a => a.uploading)) { toast('图片或附件还在上传，请稍等'); return; }
  if ((!text && !pendingAttachments.length) || !currentRoom || isSending) return;
  const recordOnly = crRecordOnly();
  const transferProblem = !recordOnly && crTransferProblem(text);
  if (transferProblem) { toast(transferProblem); return; }
  if (typeof crHistoryPager !== 'undefined' && crHistoryPager?.hasNewer) {
    const submittingRoomId = currentRoom.id;
    const ok = await crHistoryPager.ensureLatestBeforeAction();
    if (!ok || !currentRoom || currentRoom.id !== submittingRoomId || isSending) return;
  }

  const generation = _crControl.begin(currentRoom.id);
  isSending = true;
  crShowGenerationStop();
  inputEl.value = '';
  resizeInput();

  const attachments = window.ChatDocumentAttachments
    ? window.ChatDocumentAttachments.serializePending(pendingAttachments)
    : pendingAttachments.map(a => a.url);
  pendingAttachments.forEach(a => ChatImageUpload.release(a));
  pendingAttachments = [];
  renderPreview();

  // 立即显示用户消息
  playSend();
  const localRow = appendMessage({ sender: 'user', content: text, created_at: Date.now() / 1000, attachments });
  if (localRow) localRow.dataset.localEcho = '1';

  try {
    const resp = await _crControl.fetch(generation, `${API}/rooms/${currentRoom.id}/send`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ content: text, record_only: recordOnly, rps_round_id: rpsRoundId, model: chatroomModel, connor_model: chatroomConnorModel, attachments, tts_enabled: crTtsEnabled, tts_aion_voice: crTtsAionVoice, tts_connor_voice: crTtsConnorVoice, whisper_mode: crWhisperMode }),
    });

    await consumeChatroomSSE(resp);
    if (recordOnly && resp.ok && _crControl.isCurrent(generation)) toast('已保存');
  } catch (err) {
    if (generation.stopped || err.name === 'AbortError') return;
    toast('发送失败: ' + err.message);
  } finally {
    if (_crControl.isCurrent(generation)) {
      isSending = false;
      crShowGenerationSend();
      endStreamingBubble();
      crRefocusComposerAfterSend();
      _crControl.finish(generation);
    }
  }
});

function crHandleReplyFailure(data) {
  if (_crControl.active) _crControl.active.replyFailed = true;
  const row = streamingBubble?.closest('.message-row');
  const streamId = pendingStreamId || row?.id?.replace('streaming-', '');
  const failedId = data.message?.id || streamId;
  crSuppressTTSMsg(failedId);
  crSuppressTTSMsg(streamId);
  crCancelTTSMessage(failedId);
  crCancelTTSMessage(streamId);
  pendingStreamSender = null;
  pendingStreamId = null;
  // A persisted failure contains the received prefix and reason, using the
  // original stream id. Replace the provisional row with that saved content.
  // If disconnected, keep the local prefix and append a visible local notice.
  endStreamingBubble(data.message?.id === streamId ? data.message : undefined);
  messagesEl.querySelectorAll('.typing-indicator').forEach(el => el.remove());
  if (data.message) {
    if (!messagesEl.querySelector(`[data-msg-id="${data.message.id}"]`)) appendMessage(data.message);
  } else {
    appendMessage({ sender: 'system', content: data.content || '回复失败：连接中断',
      created_at: Date.now() / 1000, attachments: [{ type: 'chatroom_reply_failure' }] });
  }
  toast('本次回复未完成，原因已留在聊天中，可重新生成或删除');
  crRefocusComposerAfterSend();
}

function handleSSE(data) {
  const prefix = /^(aion|connor|resident)_/.exec(data.type)?.[1];
  // 新居民的流事件统一用 resident_ 前缀，是谁在说看事件里的 sender；认不出的居民事件不处理。
  // 匿名讨论未揭晓时，服务端把所有居民的流事件统一成 resident_ 前缀、sender 为 anon:代号。
  const sender = prefix === 'resident'
    ? ((crIsResident(data.sender) || crIsAnonymousSender(data.sender)) ? data.sender : '')
    : prefix;
  if (prefix === 'resident' && !sender) return;
  if (sender) {
    if (data.type.endsWith('_start')) crSseMessageIds[sender] = data.id;
    // A final message can arrive through native push before the old SSE catches up.
    if (crFinalMessageIds.has(crSseMessageIds[sender])) return;
  }
  switch (data.type) {
    case 'aion_start':
      crRememberTTSMsgSender(data.id, 'aion');
      appendTyping(crName('aion'));
      // 延迟创建流式气泡，等第一个 chunk 到达时再创建
      pendingStreamSender = 'aion';
      pendingStreamId = data.id;
      break;
    case 'aion_status':
      updateTypingStatus(crName('aion'), data.text, data.kitchen_lookup);
      break;
    case 'aion_chunk':
      if (pendingStreamSender && !streamingBubble) {
        startStreamingBubble(pendingStreamSender, pendingStreamId);
        pendingStreamSender = null;
        pendingStreamId = null;
      }
      feedStreamingChunk(data.content);
      break;
    case 'aion_done':
      pendingStreamSender = null;
      pendingStreamId = null;
      if (data.message === null) {
        discardStreamingBubble();
        break;
      }
      // 用服务端清理后的干净文本替换流式累积的原始文本（包含工具指令）
      if (data.message && data.message.content != null) {
        data.message.content = crStripScheduleCommands(data.message.content);
        if (streamingBubble) streamingText = data.message.content;
      }
      if (data.message?.id) crRememberTTSMsgSender(data.message.id, 'aion');
      endStreamingBubble(data.message);
      break;
    case 'connor_start':
    case 'resident_start':
      crRememberTTSMsgSender(data.id, sender);
      appendTyping(crName(sender));
      pendingStreamSender = sender;
      pendingStreamId = data.id;
      break;
    case 'connor_status':
    case 'resident_status':
      updateTypingStatus(crName(sender), data.text, data.kitchen_lookup);
      break;
    case 'connor_chunk':
    case 'resident_chunk':
      if (pendingStreamSender && !streamingBubble) {
        startStreamingBubble(pendingStreamSender, pendingStreamId);
        pendingStreamSender = null;
        pendingStreamId = null;
      }
      feedStreamingChunk(data.content);
      break;
    case 'connor_reset':
    case 'aion_reset':
    case 'resident_reset':
      resetStreamingBubble(sender);
      break;
    case 'connor_failed':
    case 'aion_failed':
    case 'resident_failed':
    case 'error':
      crHandleReplyFailure(data);
      break;
    case 'connor_done':
    case 'resident_done':
      pendingStreamSender = null;
      pendingStreamId = null;
      if (data.message === null) {
        discardStreamingBubble();
        break;
      }
      // 用服务端清理后的干净文本替换流式累积的原始文本
      if (data.message && data.message.content != null) {
        data.message.content = crStripScheduleCommands(data.message.content);
        if (streamingBubble) streamingText = data.message.content;
      }
      if (data.message?.id) crRememberTTSMsgSender(data.message.id, sender);
      endStreamingBubble(data.message);
      // 如果 connor_done 带了 message 且没有流式气泡（兼容旧路径），追加消息
      if (data.message
          && !document.getElementById(`streaming-${data.message.id}`)
          && !document.querySelector(`[data-msg-id="${data.message.id}"]`)) {
        appendMessage(data.message);
      }
      break;
    case 'connor_skipped':
    case 'aion_skipped':
    case 'resident_skipped':
      pendingStreamSender = null;
      pendingStreamId = null;
      discardStreamingBubble();
      break;
    case 'independent_start':
      appendAiChatStatus(`🔒 独立作答中… (0/${data.total || 0})`);
      break;
    case 'independent_progress':
      appendAiChatStatus(`🔒 独立作答中… (${data.completed || 0}/${data.total || 0} 完成)`);
      break;
    case 'independent_reveal':
      removeAiChatStatus();
      break;
    case 'round_start':
      appendAiChatStatus(`AI 互聊 第 ${data.round}/${data.total} 轮`);
      break;
    case 'tts_chunk':
      crEnqueueTTSChunk(data.data.msg_id, data.data.seq, data.data.url, data.data.created_at, data.data.target_client_id, data.data.text, data.data.expressive, data.data.parent_msg_id);
      break;
    case 'tts_cancel':
      crCancelTTSMessage(data.data?.msg_id);
      break;
    case 'tts_done':
      crFinishTTSForMsg(data.data.msg_id, data.data.created_at, data.data.target_client_id);
      break;
    case 'system_msg':
      if (data.message) {
        if (data.message.id) crMessagesById[data.message.id] = data.message;
        if (data.message.id && data.message.sender) crRememberTTSMsgSender(data.message.id, data.message.sender);
        if (!data.message.id || !messagesEl.querySelector(`[data-msg-id="${data.message.id}"]`)) {
          appendMessage(data.message);
        }
      }
      break;
    case 'memory_record':
      crShowMemoryRecordHint(data.msg_id, data.content);
      break;
    case 'debug':
      crHandleDebug(data);
      break;
    case 'music':
      if (data.msg_id && data.cards) {
        crMusicCards[data.msg_id] = data.cards;
        crRenderMusicCards(data.msg_id);
        scrollToBottom();
        if (data.autoplay && data.cards.length) crPlayMusicOnline(data.cards[0].id);
      }
      break;
    case 'toy_command':
      crHandleToyCommand(data);
      break;
    case 'moment_new':
      // 朋友圈动态已移至独立页面
      break;
  }
}

inputEl.addEventListener('input', scheduleInputResize);
// 移动端（手机软键盘 / Android App）回车换行，发送用屏幕上的 ➤ 按钮；
// 桌面端 Enter 发送、Shift+Enter 换行。
function crIsMobileComposer() {
  const ua = navigator.userAgent || '';
  if (/Android|iPhone|iPad|iPod|Mobile|Silk|Kindle/i.test(ua)) return true;
  // iPadOS 13+ 的 UA 伪装成 Macintosh，用触点数兜底
  return /Macintosh/i.test(ua) && (navigator.maxTouchPoints || 0) > 1;
}

// Enter 直接发送；Shift+Enter 换行。中文输入法组词时的 Enter 只用于选词，不发送。
function crComposerKey(e) {
  if (e.key !== 'Enter' || e.isComposing) return;
  if (e.shiftKey) return;
  if (crIsMobileComposer()) return;
  e.preventDefault();
  composer.requestSubmit();
}
inputEl.addEventListener('keydown', crComposerKey);

// ══════════════════════════════════════════════════
//  AI 互聊
// ══════════════════════════════════════════════════

async function triggerAiChat() {
  if (!crRequireModels()) return;
  if (!currentRoom || currentRoom.type !== 'group' || isSending || isAiChatting || isReplyOnce) return;
  if (typeof crHistoryPager !== 'undefined' && crHistoryPager?.hasNewer) {
    const targetRoomId = currentRoom.id;
    const ok = await crHistoryPager.ensureLatestBeforeAction();
    if (!ok || !currentRoom || currentRoom.id !== targetRoomId || currentRoom.type !== 'group' || isSending || isAiChatting || isReplyOnce) return;
  }
  const generation = _crControl.begin(currentRoom.id);
  isAiChatting = true;
  aiChatBtn.disabled = true;
  aiChatBtn.textContent = '⏳ 互聊中...';

  try {
    const resp = await _crControl.fetch(generation, `${API}/rooms/${currentRoom.id}/ai-chat`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model: chatroomModel, connor_model: chatroomConnorModel, tts_enabled: crTtsEnabled, tts_aion_voice: crTtsAionVoice, tts_connor_voice: crTtsConnorVoice }),
    });

    await consumeChatroomSSE(resp);
  } catch (err) {
    if (generation.stopped || err.name === 'AbortError') return;
    toast('AI 互聊失败: ' + err.message);
  } finally {
    if (_crControl.isCurrent(generation)) {
      isAiChatting = false;
      aiChatBtn.disabled = false;
      aiChatBtn.textContent = '💬 让他们聊';
      endStreamingBubble();
      removeAiChatStatus();
      _crControl.finish(generation);
    }
  }
}

async function triggerReplyOnce(speaker) {
  if (!crRequireModels()) return;
  if (!currentRoom || currentRoom.type !== 'group' || isSending || isAiChatting || isReplyOnce) return;
  if (!speaker || speaker === 'user') return;
  if (typeof crHistoryPager !== 'undefined' && crHistoryPager?.hasNewer) {
    const targetRoomId = currentRoom.id;
    const ok = await crHistoryPager.ensureLatestBeforeAction();
    if (!ok || !currentRoom || currentRoom.id !== targetRoomId || currentRoom.type !== 'group' || isSending || isAiChatting || isReplyOnce) return;
  }

  const generation = _crControl.begin(currentRoom.id);
  isReplyOnce = true;
  isAiChatting = true;
  if (replyAionBtn) replyAionBtn.disabled = true;
  if (replyConnorBtn) replyConnorBtn.disabled = true;
  if (aiChatBtn) aiChatBtn.disabled = true;
  const activeBtn = speaker === 'aion' ? replyAionBtn : replyConnorBtn;
  const oldText = activeBtn ? activeBtn.textContent : '';
  if (activeBtn) activeBtn.textContent = `${crName(speaker)} 回复中...`;

  try {
    const resp = await _crControl.fetch(generation, `${API}/rooms/${currentRoom.id}/reply-once`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        speaker,
        model: chatroomModel,
        connor_model: chatroomConnorModel,
        tts_enabled: crTtsEnabled,
        tts_aion_voice: crTtsAionVoice,
        tts_connor_voice: crTtsConnorVoice,
        whisper_mode: crWhisperMode,
      }),
    });
    await consumeChatroomSSE(resp);
  } catch (err) {
    if (generation.stopped || err.name === 'AbortError') return;
    toast(`${crName(speaker)} 回复失败: ` + err.message);
  } finally {
    if (_crControl.isCurrent(generation)) {
      isReplyOnce = false;
      isAiChatting = false;
      if (replyAionBtn) replyAionBtn.disabled = false;
      if (replyConnorBtn) replyConnorBtn.disabled = false;
      if (aiChatBtn) aiChatBtn.disabled = false;
      if (activeBtn) activeBtn.textContent = oldText;
      endStreamingBubble();
      updateHeaderActions();
      _crControl.finish(generation);
    }
  }
}

// ══════════════════════════════════════════════════
//  设置
// ══════════════════════════════════════════════════

async function renameCurrentRoom() {
  if (!currentRoom) { toast('请先选择一个房间'); return; }
  const roomId = currentRoom.id;
  const title = typeof aionPrompt === 'function'
    ? await aionPrompt('请输入新的房间名称', currentRoom.title || '', { title: '修改房间名称' })
    : prompt('修改房间名称：', currentRoom.title || '');
  if (title === null || !title.trim() || title.trim() === currentRoom.title) return;
  const nextTitle = title.trim();
  roomTitleEl.disabled = true;
  try {
    await api(`/rooms/${roomId}`, { method: 'PUT', body: JSON.stringify({ title: nextTitle }) });
    rooms = rooms.map(room => room.id === roomId ? { ...room, title: nextTitle } : room);
    if (currentRoom?.id === roomId) {
      currentRoom = { ...currentRoom, title: nextTitle };
      roomTitleEl.textContent = nextTitle;
    }
    const cached = crLoadSettingsSnapshot(roomId);
    if (cached) crSaveSettingsSnapshot({ ...cached.room, title: nextTitle }, cached.config);
    renderRoomList();
    toast('名称已修改');
  } catch (e) {
    toast(`修改失败：${e.message || '网络异常'}`, 3500);
  } finally {
    roomTitleEl.disabled = false;
  }
}

function crSettingsSnapshotBridge() {
  try { return window.top?.AppSharedData || window.AppSharedData || null; }
  catch(e) { return window.AppSharedData || null; }
}

function crSettingsSnapshotKey(roomId) {
  return `${CR_SETTINGS_SNAPSHOT_PREFIX}${roomId}`;
}

function crSaveSettingsSnapshot(room, config) {
  if (!room?.id || !config) return;
  try {
    const key = crSettingsSnapshotKey(room.id);
    const payload = JSON.stringify({ schema: 2, savedAt: Date.now(), room, config });
    localStorage.setItem(key, payload);
    if (payload.length < 900000) crSettingsSnapshotBridge()?.put?.(key, payload);
  } catch(e) {}
}

function crLoadSettingsSnapshot(roomId) {
  try {
    const key = crSettingsSnapshotKey(roomId);
    const raw = crSettingsSnapshotBridge()?.get?.(key) || localStorage.getItem(key) || '';
    const snapshot = JSON.parse(raw || 'null');
    return snapshot?.schema === 2 ? snapshot : null;
  } catch(e) { return null; }
}

function crCurrentSettingsConfig() {
  return {
    ai_name: crAiName,
    user_name: crUserName,
    connor_name: crConnorName,
    tts_enabled: crTtsEnabled,
    tts_aion_voice: crTtsAionVoice,
    tts_connor_voice: crTtsConnorVoice,
    aion_model: chatroomModel,
    connor_model: chatroomConnorModel,
    reply_order: chatroomReplyOrder,
    ambient_voice_enabled: crAmbientVoiceEnabled,
    ambient_voice_wake_word: crAmbientWakeWord,
    ambient_voice_stop_word: crAmbientStopWord,
    ambient_voice_min_chars: crAmbientMinChars,
    ambient_voice_interval_seconds: crAmbientIntervalSec,
    ambient_voice_cooldown_seconds: crAmbientCooldownSec,
    reasoning_effort: currentRoom?.reasoning_effort || 'medium',
    codex_verbosity: localStorage.getItem('aion_codex_verbosity') || 'high',
  };
}

function crModelEffort(reset = false, room = typeof currentRoom !== 'undefined' ? currentRoom : null) {
  if (typeof window !== 'undefined') window.GroupChatUpgrade?.renderResidentRoute?.(room);
  const field = document.getElementById('fieldAi302Effort');
  if (!field) return;
  const chatOnly = typeof crRoomAccess === 'function' && crRoomAccess(room) === 'chat';
  const speakers = Array.isArray(room?.current_speakers) ? room.current_speakers.map(m => m?.id) : null;
  const ids = chatOnly ? [] : (
    document.getElementById('fieldAionModel')?.style.display === 'none'
      ? ['setConnorModel']
      : ['setAionModel', 'setConnorModel'].filter(id => !speakers || speakers.includes(id === 'setAionModel' ? 'aion' : 'connor'))
  );
  const residentRoutes = chatOnly && Array.isArray(room?.resident_effort_routes) ? room.resident_effort_routes : [];
  const modelKeys = [...ids.map(id => document.getElementById(id)?.value), ...residentRoutes].filter(Boolean);
  const rows = modelKeys.map(key => chatroomModels.find(m => m.key === key));
  const native = rows.find(m => m?.provider === '302.ai');
  const mixed = native && rows.some(m => m && m.provider !== '302.ai');
  const regular = document.getElementById('fieldReasoningEffort');
  if (room?.resident_direct && native && !mixed && regular.style.display !== 'none') {
    const effort = document.getElementById('setReasoningEffort');
    if (effort?.dataset.initial) effort.value = effort.dataset.initial;
  }
  regular.style.display = native && !mixed ? 'none' : '';
  const regularEffortEl = document.getElementById('setReasoningEffort');
  const regularHintEl = document.getElementById('hintReasoningEffort');
  const nonNativeRows = rows.filter(m => m && m.provider !== '302.ai' && m.effort_capability);
  if (regularEffortEl && nonNativeRows.length && typeof window !== 'undefined' && window.AionEffortUI && regular.style.display !== 'none') {
    const caps = nonNativeRows.map(m => m.effort_capability);
    let combinedCap = caps[0];
    if (caps.length > 1) {
      const supportedCaps = caps.filter(c => c.state === 'supported');
      if (caps.every(c => c.state === 'unsupported')) {
        combinedCap = caps[0];
      } else if (caps.some(c => c.state === 'unsupported')) {
        combinedCap = {
          state: 'supported',
          supported_efforts: [],
          configurable_efforts: [],
          note: '有模型不支持手动档位，请沿用原有默认或选择模型默认',
        };
      } else if (supportedCaps.length) {
        let common = [...(supportedCaps[0].supported_efforts || [])];
        for (let i = 1; i < supportedCaps.length; i++) {
          const set = new Set(supportedCaps[i].supported_efforts || []);
          common = common.filter(v => set.has(v));
        }
        const hasUnknown = caps.some(c => c.state === 'unknown');
        combinedCap = {
          state: 'supported',
          supported_efforts: common,
          configurable_efforts: common,
          default_effort: supportedCaps[0].default_effort,
          allow_unset: true,
          labels: supportedCaps[0].labels || {},
          note: hasUnknown ? '多模型共用档位，仅展示已知模型的交集档位（能力未知线路以上游为准）' : (common.length ? '多模型共用档位，已取各模型支持交集' : '当前所选多个模型无共同支持的推理档位，建议选择「未设置」'),
        };
      } else {
        combinedCap = caps.find(c => c.state === 'unknown') || caps[0];
      }
    }
    const curVal = regularEffortEl.dataset.windowEffortExplicit !== undefined
      ? regularEffortEl.dataset.windowEffortExplicit
      : regularEffortEl.value;
    window.AionEffortUI.renderSelect(regularEffortEl, combinedCap, curVal, {
      allowUnset: true,
      allowInherit: true,
      unsetLabel: combinedCap.default_effort ? `未设置（默认：${window.AionEffortUI.labelFor(combinedCap.default_effort, combinedCap)}）` : '未设置（上游默认）',
      hintEl: regularHintEl,
    });
  }
  const wasNative = field.style.display !== 'none';
  field.style.display = native ? '' : 'none';
  const cache = document.getElementById('setFableCache');
  const fable = !chatOnly && rows.find(m => m?.fable_cache);
  document.getElementById('fieldFableCache').style.display = fable ? '' : 'none';
  if (reset || !cache.dataset.initial) cache.value = cache.dataset.initial = fable?.fable_cache || '';
  const el = document.getElementById('setAi302Effort');
  if (room?.resident_direct) {
    // 同类线路之间沿用控件里的草稿及原基线，即使新线路的默认值恰好等于草稿。
    const hasDraft = !reset && wasNative && el.value && el.value !== el.dataset.initial;
    if (!native || !hasDraft) {
      el.value = el.dataset.initial = native ? el.dataset.windowEffort || native.ai302_effort || 'high' : '';
    }
  } else {
    if (reset || !el.dataset.initial) el.value = el.dataset.initial = el.dataset.windowEffort || native?.ai302_effort || '';
    if (native && !el.value) el.value = el.dataset.initial = 'high';
  }
}

function crPopulateSettings(room, cfg = {}) {
  if (!room) return;
  // 只按传入房间渲染面板，不借此回写 currentRoom（防止旧本地缓存覆盖权威房间状态）。
  if (typeof crApplyRoomAccess === 'function' && typeof currentRoom !== 'undefined' && currentRoom?.id === room.id) {
    crApplyRoomAccess(room);
  }
  applyChatroomNames(cfg);
  if (cfg.tts_enabled !== undefined) crTtsEnabled = !!cfg.tts_enabled;
  if (cfg.tts_aion_voice !== undefined) crTtsAionVoice = cfg.tts_aion_voice || '';
  if (cfg.tts_connor_voice !== undefined) crTtsConnorVoice = cfg.tts_connor_voice || '';
  document.getElementById('setTtsEnabled').checked = crTtsEnabled;
  if (document.getElementById('setTtsAionVoice')) document.getElementById('setTtsAionVoice').value = crTtsAionVoice;
  if (document.getElementById('setTtsConnorVoice')) document.getElementById('setTtsConnorVoice').value = crTtsConnorVoice;
  crApplyAmbientVoiceConfig({ ...crCurrentSettingsConfig(), ...cfg });

  document.getElementById('setContextLimit').value = room.context_limit || room.context_minutes || 30;
  document.getElementById('setAiRounds').value = room.ai_chat_rounds || 1;
  chatroomModel = room.aion_model || cfg.aion_model || chatroomModel;
  chatroomConnorModel = room.connor_model || cfg.connor_model || chatroomConnorModel || 'Codex';
  document.getElementById('setAionModel').innerHTML = renderModelOptions(chatroomModel);
  document.getElementById('setConnorModel').innerHTML = renderModelOptions(chatroomConnorModel);
  const effortEl = document.getElementById('setReasoningEffort');
  if (effortEl) {
    const hasExplicit = Object.prototype.hasOwnProperty.call(cfg, 'reasoning_effort_explicit');
    const normalizedEffort = String(hasExplicit ? (cfg.reasoning_effort_explicit ?? 'inherit') : (cfg.reasoning_effort || room.reasoning_effort || 'medium')).toLowerCase();
    if (hasExplicit) {
      effortEl.dataset.windowEffortExplicit = normalizedEffort;
    } else {
      delete effortEl.dataset.windowEffortExplicit;
    }
    effortEl.value = effortEl.dataset.initial = normalizedEffort;
  }
  const verbosityEl = document.getElementById('setCodexVerbosity');
  if (verbosityEl) {
    const verbosity = String(cfg.codex_verbosity || localStorage.getItem('aion_codex_verbosity') || 'high').toLowerCase();
    verbosityEl.value = ['low', 'medium', 'high'].includes(verbosity) ? verbosity : 'high';
  }

  document.getElementById('optAion').textContent = `${crAiName} 优先`;
  document.getElementById('optConnor').textContent = `${crConnorName} 优先`;
  chatroomReplyOrder = cfg.reply_order || chatroomReplyOrder || 'random';
  document.getElementById('setReplyOrder').value = chatroomReplyOrder;
  updateHeaderActions();

  const isConnor1v1 = room.type === 'connor_1v1';
  const isFullAccess = typeof crRoomAccess !== 'function' || crRoomAccess(room) === 'full';
  document.getElementById('settingsOverlay').classList.toggle('is-private-room', isConnor1v1);
  document.getElementById('fieldAiRounds').style.display = isConnor1v1 ? 'none' : '';
  document.getElementById('fieldReplyOrder').style.display = (isConnor1v1 || !isFullAccess) ? 'none' : '';
  document.getElementById('fieldAionModel').style.display = isConnor1v1 ? 'none' : '';
  document.getElementById('setAi302Effort').dataset.windowEffort = cfg.ai302_effort || '';
  crModelEffort(true, room);
  document.getElementById('fieldAionVoice').style.display = isConnor1v1 ? 'none' : '';
  const crossToggle = document.getElementById('setIncludeCrossMessages');
  if (crossToggle) crossToggle.checked = room?.include_cross_messages !== false;
  const crossLabel = document.getElementById('labelIncludeCrossMessages');
  if (crossLabel) {
    crossLabel.textContent = isConnor1v1 ? '加入群聊消息' : '加入跨窗口历史（其他群聊与私聊）';
  }
  const peerDmField = document.getElementById('fieldIncludePeerDm');
  if (peerDmField) peerDmField.style.display = isConnor1v1 ? '' : 'none';
  const peerDmToggle = document.getElementById('setIncludePeerDm');
  if (peerDmToggle) {
    peerDmToggle.checked = typeof room?.include_peer_dm === 'boolean'
      ? room.include_peer_dm
      : room?.include_cross_messages !== false;
  }
  if (typeof window !== 'undefined') window.GroupChatUpgrade?.renderGroupSettings?.(room);
  const stewardField = document.getElementById('fieldStewardSentinelRoute');
  if (stewardField) {
    stewardField.hidden = !room?.steward;
    if (room?.steward) {
      const sel = document.getElementById('setStewardSentinelRoute');
      const allowed = ['dtmaas_ds_flash', 'follow_global', 'codex_luna_6', 'codex_luna', 'original'];
      const route = allowed.includes(room.steward_sentinel_route) ? room.steward_sentinel_route : 'dtmaas_ds_flash';
      if (sel) sel.value = route;
      const hint = document.getElementById('stewardSentinelHint');
      if (hint) {
        hint.textContent = cfg.dtmaas_ready === false
          ? '仅用于事务管家的每日整理与追问，不影响其他哨兵。（尚未配置 DTMaaS API Key，可在首页设置页填写）'
          : '仅用于事务管家的每日整理与追问，不影响其他哨兵。';
      }
    }
  }
  const stewardOrganizeField = document.getElementById('fieldStewardOrganize');
  if (stewardOrganizeField) {
    stewardOrganizeField.hidden = !room?.steward;
    const resultEl = document.getElementById('stewardOrganizeResult');
    if (resultEl && resultEl.dataset.roomId !== String(room?.id || '')) {
      resultEl.hidden = true;
      resultEl.textContent = '';
      resultEl.dataset.roomId = String(room?.id || '');
    }
  }
}

async function openSettings() {
  if (!currentRoom) { toast('请先选择一个房间'); return; }

  const roomId = currentRoom.id;
  const openStartedAt = Date.now();
  crSettingsDirtyAt = 0;
  crSettingsLoadingRoomId = roomId;
  document.getElementById('settingsOverlay').classList.add('active');
  crApplyIntimacyState({
    enabled: crIntimacyEnabled(roomId),
    state: crIntimacyEnabled(roomId) ? 'armed' : 'off',
  });
  crSyncIntimacy(roomId);
  const cached = crLoadSettingsSnapshot(roomId);
  const openMutationSeq = typeof crGetRoomMutationSeq === 'function' ? crGetRoomMutationSeq(roomId) : undefined;
  const previewRoom = cached?.room
    ? (typeof crMergeCachedSettingsRoom === 'function'
      ? crMergeCachedSettingsRoom(cached.room, currentRoom)
      : { ...cached.room, ...currentRoom })
    : currentRoom;
  crPopulateSettings(previewRoom, cached?.config || crCurrentSettingsConfig());
  crLoadTTSVoices(); // 音色慢也不阻塞主要设置。
  if (!chatroomModels.length) fetchChatroomModels().catch(e => toast(e.message || '模型列表刷新失败'));

  try {
    const result = await api(`/rooms/${roomId}/settings`, { timeoutMs: 10000 });
    if (crSettingsLoadingRoomId !== roomId || currentRoom?.id !== roomId) return;
    const applied = typeof crSyncRoomMembersState === 'function'
      ? crSyncRoomMembersState(roomId, result.room, {
          syncModelSelects: false,
          fullRoom: true,
          expectedMutationSeq: openMutationSeq,
          refreshEffort: false,
          updateSnapshot: false,
        })
      : (() => {
          if (result.room) {
            if (typeof result.room.legacy_scene === 'boolean') currentRoom.legacy_scene = result.room.legacy_scene;
            if (Array.isArray(result.room.current_speakers)) currentRoom.current_speakers = result.room.current_speakers;
            if (Array.isArray(result.room.resident_effort_routes)) {
              currentRoom.resident_effort_routes = result.room.resident_effort_routes;
            }
          }
          return true;
        })();
    if (!applied) {
      const effortEl302 = document.getElementById('setAi302Effort');
      if (effortEl302 && !effortEl302.dataset.windowEffort && result.config?.ai302_effort) {
        effortEl302.dataset.windowEffort = result.config.ai302_effort;
        if (!crSettingsDirtyAt && effortEl302.value === effortEl302.dataset.initial) {
          effortEl302.value = effortEl302.dataset.initial = result.config.ai302_effort;
        }
      }
      crModelEffort(false, currentRoom);
      return;
    }
    crSaveSettingsSnapshot(result.room, result.config);
    if (!crSettingsDirtyAt || crSettingsDirtyAt <= openStartedAt) {
      crPopulateSettings(result.room, result.config);
    } else {
      const effortEl302 = document.getElementById('setAi302Effort');
      if (effortEl302 && !effortEl302.dataset.windowEffort && result.config?.ai302_effort) {
        effortEl302.dataset.windowEffort = result.config.ai302_effort;
      }
      crModelEffort(false, currentRoom);
    }
  } catch(e) {
    if (!cached) toast(e.message || '设置刷新失败，当前显示本地值');
  }
}

function closeSettings() {
  crSettingsLoadingRoomId = null;
  document.getElementById('settingsOverlay').classList.remove('active');
}

// ── 人设页面 ──
const CR_PERSONA_SECTIONS = [
  { key: 'identity_core', label: '核心身份', lock: 'locked', wide: true },
  { key: 'relationship_core', label: '关系锚点', lock: 'adaptive', wide: true },
  { key: 'personality_core', label: '人格与判断', lock: 'adaptive', wide: true },
  { key: 'communication_style', label: '表达与互动方式', lock: 'adaptive', wide: true },
  { key: 'boundaries_and_forbidden', label: '边界与禁忌', lock: 'adaptive', wide: true },
  { key: 'relationship_protocol', label: '协议边界', lock: 'adaptive', wide: true },
  { key: 'tool_and_capability_rules', label: '能力与工具规则', lock: 'guarded' },
  { key: 'prompt_hygiene_rules', label: '提示边界', lock: 'guarded' },
  { key: 'evolution_notes', label: '用户信息', lock: 'guarded' },
];
const CR_PERSONA_LOCK_LABELS = {
  locked: '锁定',
  guarded: '审慎',
  adaptive: '可进化',
  temporary: '临时',
};
let crPersonaRendered = false;
let crEvolutionPanel = null;
let crPersonaResizeBound = false;
let crPersonaViewportWidth = window.innerWidth;
const crPersonaResizeFrames = new WeakMap();
const crPersonaTextareaMetrics = new WeakMap();

function crPersonaFieldId(key) {
  return `personaSection_${key}`;
}

function crCompactJoin(parts) {
  return parts.map(part => (part || '').trim()).filter(Boolean).join('\n\n');
}

function crEstimatePersonaRows(text) {
  const lines = String(text || '').split('\n');
  return lines.reduce((count, line) => count + Math.max(1, Math.ceil(line.length / 56)), 0);
}

function crResizePersonaTextarea(el) {
  if (!el) return;
  let metrics = crPersonaTextareaMetrics.get(el);
  if (!metrics) {
    const style = window.getComputedStyle(el);
    metrics = {
      lineHeight: parseFloat(style.lineHeight) || 19,
      verticalPadding: (parseFloat(style.paddingTop) || 0) + (parseFloat(style.paddingBottom) || 0) + 2,
    };
    crPersonaTextareaMetrics.set(el, metrics);
  }
  const estimatedRows = crEstimatePersonaRows(el.value);
  const charCount = String(el.value || '').length;
  const minRows = (charCount > 220 || estimatedRows > 12)
    ? 14
    : (charCount > 60 || estimatedRows > 5)
      ? 10
      : (charCount > 0 ? 5 : 4);
  const minHeight = Math.round((metrics.lineHeight * minRows) + metrics.verticalPadding);
  const maxHeight = Math.max(220, Math.min(window.innerHeight * 0.56, 560));
  el.style.height = 'auto';
  const scrollHeight = el.scrollHeight;
  const nextHeight = Math.min(Math.max(scrollHeight, minHeight), maxHeight);
  el.style.height = `${nextHeight}px`;
  el.style.overflowY = scrollHeight > maxHeight ? 'auto' : 'hidden';
}

function crSchedulePersonaTextareaResize(el) {
  if (!el || crPersonaResizeFrames.has(el)) return;
  const frame = requestAnimationFrame(() => {
    crPersonaResizeFrames.delete(el);
    crResizePersonaTextarea(el);
  });
  crPersonaResizeFrames.set(el, frame);
}

function crResizePersonaTextareas(root = document) {
  root.querySelectorAll?.('.persona-section textarea, #personaExtraText').forEach(crResizePersonaTextarea);
}

function crHandlePersonaViewportResize() {
  const nextWidth = window.innerWidth;
  if (nextWidth === crPersonaViewportWidth) return;
  crPersonaViewportWidth = nextWidth;
  if (document.getElementById('personaOverlay')?.classList.contains('active')) {
    crResizePersonaTextareas(document.getElementById('personaOverlay'));
  }
}

function crPersonaSectionForHeading(heading) {
  const text = String(heading || '').toLowerCase();
  const bare = text.replace(/^#{1,6}\s*/, '').replace(/^\*\*/, '').replace(/\*\*$/, '').trim();
  const userName = String(crUserName || '').trim().toLowerCase();
  if (
    text.includes('用户信息') ||
    text.includes('用户资料') ||
    text.includes('用户档案') ||
    text.includes('用户设定') ||
    text.includes('user info') ||
    text.includes('user profile') ||
    (userName && (bare === userName || (bare.includes(userName) && (
      bare.includes('信息') ||
      bare.includes('资料') ||
      bare.includes('档案') ||
      bare.includes('设定') ||
      bare.includes('profile')
    ))))
  ) return 'evolution_notes';
  if (text.includes('协议') || text.includes('protocol')) return 'relationship_protocol';
  if (text.includes('prompt') || text.includes('system') || text.includes('叙事') || text.includes('安全')) return 'prompt_hygiene_rules';
  if (text.includes('能力') || text.includes('工具') || text.includes('tool')) return 'tool_and_capability_rules';
  if (text.includes('边界') || text.includes('禁止') || text.includes('forbidden') || text.includes('boundary')) return 'boundaries_and_forbidden';
  if (text.includes('说话') || text.includes('表达') || text.includes('互动') || text.includes('情绪') || text.includes('提醒') || text.includes('communication')) return 'communication_style';
  if (text.includes('人格') || text.includes('性格') || text.includes('判断') || text.includes('personality')) return 'personality_core';
  if (text.includes('关系') || text.includes('锚点') || text.includes('relationship')) return 'relationship_core';
  if (text.includes('身份') || text.includes('identity')) return 'identity_core';
  return 'evolution_notes';
}

function crMigratePersonaSections(text) {
  const clean = (text || '').replace(/\r\n/g, '\n').trim();
  const result = {};
  if (!clean) return result;
  const headingRe = /^(#{1,6}\s+.+|\*\*[^*\n]+\*\*)\s*$/gm;
  const matches = [...clean.matchAll(headingRe)];
  if (!matches.length) {
    result.identity_core = clean;
    return result;
  }
  const intro = clean.slice(0, matches[0].index).trim();
  if (intro) result.identity_core = intro;
  matches.forEach((match, index) => {
    const bodyStart = match.index + match[0].length;
    const bodyEnd = index + 1 < matches.length ? matches[index + 1].index : clean.length;
    const body = clean.slice(bodyStart, bodyEnd).trim();
    if (!body) return;
    const key = crPersonaSectionForHeading(match[1]);
    const block = `${match[1].trim()}\n${body}`.trim();
    result[key] = result[key] ? `${result[key]}\n\n${block}` : block;
  });
  return result;
}

function crNormalizePersonaSections(cfg) {
  const stored = cfg?.connor_persona_sections || {};
  if (!stored || !Object.keys(stored).length) return crMigratePersonaSections(cfg?.connor_persona || '');
  return {
    identity_core: stored.identity_core || '',
    relationship_core: stored.relationship_core || '',
    personality_core: crCompactJoin([stored.personality_core, stored.personality_traits]),
    communication_style: crCompactJoin([
      stored.communication_style,
      stored.speech_style,
      stored.interaction_rules,
      stored.emotional_modes,
      stored.care_and_reminders,
    ]),
    boundaries_and_forbidden: stored.boundaries_and_forbidden || '',
    relationship_protocol: stored.relationship_protocol || '',
    tool_and_capability_rules: stored.tool_and_capability_rules || '',
    prompt_hygiene_rules: crCompactJoin([stored.prompt_hygiene_rules, stored.security_narrative_rules]),
    evolution_notes: stored.evolution_notes || '',
  };
}

function crRenderPersonaSections() {
  const container = document.getElementById('personaSections');
  if (!container || crPersonaRendered) return;
  container.innerHTML = CR_PERSONA_SECTIONS.map(section => `
    <details class="persona-section ${section.wide ? 'wide' : ''}">
      <summary>
        <span class="persona-section-title">${section.label}</span>
        <span class="persona-lock ${section.lock}">${CR_PERSONA_LOCK_LABELS[section.lock] || section.lock}</span>
      </summary>
      <textarea id="${crPersonaFieldId(section.key)}" spellcheck="false"></textarea>
    </details>
  `).join('');
  container.querySelectorAll('.persona-section').forEach(sectionEl => {
    sectionEl.addEventListener('toggle', () => crResizePersonaTextareas(sectionEl));
  });
  container.querySelectorAll('textarea').forEach(textarea => {
    textarea.addEventListener('input', () => crSchedulePersonaTextareaResize(textarea));
  });
  document.getElementById('personaExtraText')?.addEventListener('input', event => crSchedulePersonaTextareaResize(event.currentTarget));
  if (!crPersonaResizeBound) {
    window.addEventListener('resize', crHandlePersonaViewportResize, { passive: true });
    crPersonaResizeBound = true;
  }
  document.getElementById('personaConnorName')?.addEventListener('input', crSyncPersonaNameLabels);
  crEnsureEvolutionPanel();
  crPersonaRendered = true;
}

function crFillPersonaSections(values = {}) {
  CR_PERSONA_SECTIONS.forEach(section => {
    const el = document.getElementById(crPersonaFieldId(section.key));
    if (el) {
      el.value = values?.[section.key] || '';
      crResizePersonaTextarea(el);
    }
  });
  crResizePersonaTextarea(document.getElementById('personaExtraText'));
}

function crCollectPersonaSections() {
  return CR_PERSONA_SECTIONS.reduce((acc, section) => {
    acc[section.key] = (document.getElementById(crPersonaFieldId(section.key))?.value || '').trim();
    return acc;
  }, {});
}

function crCompilePersonaSections() {
  return CR_PERSONA_SECTIONS.map(section => {
    const value = (document.getElementById(crPersonaFieldId(section.key))?.value || '').trim();
    return value ? `[${section.label}]\n${value}` : '';
  }).filter(Boolean).join('\n\n');
}

function crCurrentPersonaName() {
  return (document.getElementById('personaConnorName')?.value || '').trim() || crConnorName || '第二AI';
}

function crSyncPersonaNameLabels() {
  const name = crCurrentPersonaName();
  const title = document.getElementById('personaPageTitle');
  if (title) title.textContent = `🎭 ${name} 人设`;
  crEvolutionPanel?.setActorName();
}

function crEnsureEvolutionPanel() {
  if (crEvolutionPanel || !window.PersonaEvolutionPanel) return crEvolutionPanel;
  const rootEl = document.getElementById('crPersonaEvolutionRoot');
  const modalEl = document.getElementById('crPersonaEvolutionModal');
  if (!rootEl || !modalEl) return null;
  crEvolutionPanel = window.PersonaEvolutionPanel.mount({
    rootEl,
    modalEl,
    actorSlug: 'connor',
    getActorName: crCurrentPersonaName,
    notify: toast,
    beforeReview: () => crSavePersona({ keepOpen: true, silent: true }),
    onAfterRollback: async (res) => {
      if (res?.restored_sections) {
        crFillPersonaSections(crNormalizePersonaSections({ connor_persona_sections: res.restored_sections }));
      }
    },
  });
  return crEvolutionPanel;
}

async function crOpenPersona() {
  crRenderPersonaSections();
  crEnsureEvolutionPanel();
  document.getElementById('personaOverlay').classList.add('active');
  closeSidebar();
  try {
    const cfg = await api('/config');
    applyChatroomNames(cfg);
    document.getElementById('personaConnorName').value = cfg.connor_name || '第二AI';
    document.getElementById('personaExtraEnabled').checked = !!cfg.connor_persona_extra_enabled;
    document.getElementById('personaExtraText').value = cfg.connor_persona_extra || '';
    crFillPersonaSections(crNormalizePersonaSections(cfg));
    crSyncPersonaNameLabels();
    if (crEvolutionPanel) await crEvolutionPanel.load();
  } catch(e) {
    console.error(e);
    toast('人设加载失败');
  }
}

function crClosePersona() {
  document.getElementById('personaOverlay').classList.remove('active');
  crEvolutionPanel?.closeModal();
}

async function crSavePersona(options = {}) {
  const name = document.getElementById('personaConnorName').value.trim();
  const extraEnabled = document.getElementById('personaExtraEnabled').checked;
  const extra = document.getElementById('personaExtraText').value;
  const sections = crCollectPersonaSections();
  const persona = crCompilePersonaSections();
  await api('/config', {
    method: 'PUT',
    body: JSON.stringify({
      connor_name: name || undefined,
      connor_persona: persona,
      connor_persona_sections: sections,
      connor_persona_evolution_enabled: crEvolutionPanel ? crEvolutionPanel.getFormalEnabled() : undefined,
      connor_persona_micro_anchor_enabled: crEvolutionPanel ? crEvolutionPanel.getMicroAnchorEnabled() : undefined,
      connor_persona_extra_enabled: extraEnabled,
      connor_persona_extra: extra,
    }),
  });
  if (name) applyChatroomNames({ connor_name: name });
  crSyncPersonaNameLabels();
  if (!options.keepOpen) crClosePersona();
  if (!options.silent) toast('人设已保存');
}

async function saveSettings() {
  if (!currentRoom) return;
  const roomId = currentRoom.id;
  const saveMutationSeq = typeof crGetRoomMutationSeq === 'function' ? crGetRoomMutationSeq(roomId) : undefined;
  const btn = document.getElementById('saveSettingsBtn');
  const oldText = btn?.textContent || '保存';
  if (btn) { btn.disabled = true; btn.textContent = '保存中...'; }
  const nextReplyOrder = document.getElementById('setReplyOrder').value || 'random';
  const nextAionModel = document.getElementById('setAionModel')?.value || chatroomModel;
  const nextConnorModel = document.getElementById('setConnorModel')?.value || chatroomConnorModel || 'Codex';
  const effortEl = document.getElementById('setReasoningEffort');
  const initialEffort = effortEl?.dataset.initial;
  const nextReasoningEffort = effortEl?.disabled || document.getElementById('fieldReasoningEffort')?.style.display === 'none'
    ? undefined : effortEl?.value;
  const effort = document.getElementById('setAi302Effort');
  const cache = document.getElementById('setFableCache');
  const next302 = {};
  if (effort && document.getElementById('fieldAi302Effort')?.style.display !== 'none' && effort.value !== effort.dataset.initial)
    next302.ai302_effort = effort.value;
  if (cache && document.getElementById('fieldFableCache')?.style.display !== 'none' && cache.value !== cache.dataset.initial)
    next302.fable_cache = cache.value;
  const nextCodexVerbosity = document.getElementById('setCodexVerbosity')?.value || '';
  const ambient = crAmbientReadInputs();
  const chatOnly = typeof crRoomAccess === 'function' && crRoomAccess(currentRoom) === 'chat';
  const contextLimit = parseInt(document.getElementById('setContextLimit').value) || 30;
  const groupUpgradeInputs = (currentRoom?.type === 'group' && typeof window !== 'undefined' && window.GroupChatUpgrade?.readGroupSettingsInputs)
    ? window.GroupChatUpgrade.readGroupSettingsInputs()
    : {};
  const stewardRoutePayload = (currentRoom?.steward && document.getElementById('setStewardSentinelRoute'))
    ? { steward_sentinel_route: document.getElementById('setStewardSentinelRoute').value }
    : {};
  const payload = chatOnly ? {
      context_limit: contextLimit,
      ...stewardRoutePayload,
      ...(currentRoom?.type === 'group'
        ? { ai_chat_rounds: parseInt(document.getElementById('setAiRounds').value) || 1, ...groupUpgradeInputs }
        : {}),
  } : {
      context_limit: contextLimit,
      ...stewardRoutePayload,
      ai_chat_rounds: parseInt(document.getElementById('setAiRounds').value) || 1,
      include_cross_messages: !!document.getElementById('setIncludeCrossMessages')?.checked,
      ...(currentRoom?.type === 'connor_1v1'
        ? { include_peer_dm: !!document.getElementById('setIncludePeerDm')?.checked }
        : groupUpgradeInputs),
      aion_model: nextAionModel,
      connor_model: nextConnorModel,
      tts_enabled: !!document.getElementById('setTtsEnabled').checked,
      tts_aion_voice: document.getElementById('setTtsAionVoice').value,
      tts_connor_voice: document.getElementById('setTtsConnorVoice').value,
      reply_order: nextReplyOrder,
      ...ambient,
  };

  let result;
  const commitRoomState = () => {
    if (!result) return;
    const nextRoom = {
      ...(result.room || {}),
      context_limit: result.room?.context_limit || payload.context_limit,
    };
    if (typeof crSyncRoomMembersState === 'function') {
      const applied = crSyncRoomMembersState(roomId, nextRoom, {
        syncModelSelects: false,
        fullRoom: true,
        expectedMutationSeq: saveMutationSeq,
        markMutation: true,
        updateSnapshot: false,
      });
      if (!applied) {
        // 保存期间若已有更新的成员/线路变动，仅落盘本次非成员类本地字段，绝不回滚权限与成员线路投影。
        const safeFields = { context_limit: nextRoom.context_limit };
        if (typeof nextRoom.ai_chat_rounds === 'number') safeFields.ai_chat_rounds = nextRoom.ai_chat_rounds;
        if (nextRoom.reasoning_effort !== undefined) safeFields.reasoning_effort = nextRoom.reasoning_effort;
        if (nextRoom.ai302_effort !== undefined) safeFields.ai302_effort = nextRoom.ai302_effort;
        rooms = rooms.map(room => room.id === roomId ? { ...room, ...safeFields } : room);
        if (currentRoom?.id === roomId) currentRoom = { ...currentRoom, ...safeFields };
      }
      const latest = (currentRoom?.id === roomId ? currentRoom : rooms.find(r => r.id === roomId)) || nextRoom;
      crSaveSettingsSnapshot(latest, result.config || payload);
    } else {
      if (currentRoom?.id === roomId) {
        currentRoom = { ...currentRoom, ...nextRoom };
        roomTitleEl.textContent = currentRoom.title;
      }
      rooms = rooms.map(room => room.id === roomId ? { ...room, ...nextRoom } : room);
      if (typeof crApplyRoomAccess === 'function') crApplyRoomAccess();
      updateHeaderActions();
      crSaveSettingsSnapshot((currentRoom?.id === roomId ? currentRoom : rooms.find(r => r.id === roomId)) || nextRoom, result.config || payload);
    }
    renderRoomList();
  };

  try {
    try {
      result = await api(`/rooms/${roomId}/settings`, {
        method: 'PATCH', body: JSON.stringify(payload), timeoutMs: 15000,
      });
    } catch(saveError) {
      if (saveError?.status && saveError.status < 500) throw saveError;
      // 超时可能发生在服务器已落盘之后；只读核对避免误报失败。
      const checked = await api(`/rooms/${roomId}/settings`, { timeoutMs: 8000 }).catch(() => null);
      if (!checked || !Object.entries(payload).every(([key, value]) =>
        (key === 'speak_mode' || key === 'length_preset' || key === 'scene_context'
          ? checked.room?.group_options?.[key]
          : (key === 'context_limit' || key === 'ai_chat_rounds' || key === 'include_cross_messages' || key === 'include_peer_dm'
            ? checked.room?.[key]
            : checked.config?.[key])) === value)) {
        throw saveError;
      }
      result = { ok: true, ...checked };
    }

    for (const [field, value, input] of [
      ['reasoning_effort', nextReasoningEffort, effortEl],
      ['ai302_effort', next302.ai302_effort, effort],
    ]) {
      if (value === undefined || (field === 'reasoning_effort' && value === initialEffort)) continue;
      const native = field === 'ai302_effort';
      const latestRoom = currentRoom?.id === roomId ? currentRoom : rooms.find(room => room.id === roomId);
      if (latestRoom?.resident_direct) {
        const routeKey = latestRoom.resident_effort_routes?.[0];
        const provider = chatroomModels.find(row => row.key === routeKey)?.provider;
        if (!provider || (provider === '302.ai') !== native) {
          throw new Error('本窗口线路已变化，请按当前线路重新选择推理强度');
        }
      }
      const savedEffort = value === 'inherit' ? null : value;
      const reqBody = { scope: 'room', window_id: roomId, native, reasoning_effort: savedEffort };
      const response = await fetch('/api/settings/siwc_reasoning_effort', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(reqBody),
      });
      if (!response.ok) {
        let errDetail = '推理强度未保存';
        try { const errJson = await response.json(); if (errJson?.detail) errDetail = errJson.detail; } catch (_) {}
        throw new Error(errDetail);
      }
      if (currentRoom?.id === roomId && input?.dataset) {
        input.dataset.initial = value;
        if (native) input.dataset.windowEffort = value;
        else if (input.dataset.windowEffortExplicit !== undefined) input.dataset.windowEffortExplicit = value;
      }
      if (result.config) Object.assign(result.config, { [field]: savedEffort, [field + '_explicit']: savedEffort });
      if (result.room) Object.assign(result.room, { [field]: savedEffort, [field + '_explicit']: savedEffort });
    }

    if (!chatOnly) {
      chatroomModel = result.config?.aion_model || nextAionModel;
      chatroomConnorModel = result.config?.connor_model || nextConnorModel;
      if (next302.fable_cache) {
        const response = await fetch('/api/settings', {
          method: 'PUT', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ fable_cache: next302.fable_cache }),
        });
        if (!response.ok) throw new Error('302.AI 模型选项未保存');
        if (cache?.dataset) cache.dataset.initial = next302.fable_cache;
        for (const row of chatroomModels) {
          if (row.fable_cache && next302.fable_cache) row.fable_cache = next302.fable_cache;
        }
      }
      if (nextCodexVerbosity && ['low', 'medium', 'high'].includes(nextCodexVerbosity)) {
        localStorage.setItem('aion_codex_verbosity', nextCodexVerbosity);
        if (result.config) result.config.codex_verbosity = nextCodexVerbosity;
        await fetch('/api/settings/codex_verbosity', {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ codex_verbosity: nextCodexVerbosity }),
        }).catch(() => {});
      }
      crTtsEnabled = !!(result.config?.tts_enabled ?? payload.tts_enabled);
      crTtsAionVoice = result.config?.tts_aion_voice ?? payload.tts_aion_voice;
      crTtsConnorVoice = result.config?.tts_connor_voice ?? payload.tts_connor_voice;
      chatroomReplyOrder = result.config?.reply_order || nextReplyOrder;
      crApplyAmbientVoiceConfig(result.config || payload);
      crTtsPlaybackActiveAt = Date.now() / 1000;
      crSendTTSState();
      updateHeaderActions();
      crAmbientSyncRunning().catch(() => {});
    }

    commitRoomState();
    if (currentRoom?.id === roomId) closeSettings();
    toast('已保存');
  } catch(e) {
    commitRoomState();
    toast(`保存失败：${e.message || '网络异常'}`, 3500);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = oldText; }
  }
}

async function triggerDigest() {
  if (!currentRoom) return;
  const { id: roomId, resident_direct: resident } = currentRoom;
  if (resident?.id) {
    const actor = resident.id;
    if (crPendingResidentDigests.has(actor)) return;
    crPendingResidentDigests.add(actor);
    crApplyRoomAccess();
    try {
      const result = await api('/rooms/' + encodeURIComponent(roomId) + '/digest', {
        method: 'POST', timeoutMs: 120000,
      });
      if (currentRoom?.id !== roomId) return;
      const outcome = result?.residents?.[actor];
      if (outcome?.ok !== true) throw new Error(outcome?.message || '未收到整理结果');
      if (!Number.isInteger(outcome.processed) || outcome.processed < 0
          || !Number.isInteger(outcome.created) || outcome.created < 0
          || (!outcome.processed && outcome.created)) throw new Error('整理结果不完整');
      toast(!outcome.processed ? '暂无需要整理的新消息'
        : outcome.created ? '整理完成，新增 ' + outcome.created + ' 条记忆' : '整理完成，没有新增记忆');
    } catch (err) {
      if (currentRoom?.id === roomId) toast(err.message || '整理失败');
    } finally {
      crPendingResidentDigests.delete(actor);
      crApplyRoomAccess();
    }
    return;
  }
  toast('正在总结记忆...');
  const result = await api(`/rooms/${currentRoom.id}/digest`, {
    method: 'POST',
    body: JSON.stringify({ connor_model: chatroomConnorModel })
  });
  toast(result.message || '总结完成');
  loadMemories();
}

// ══════════════════════════════════════════════════
//  记忆库
// ══════════════════════════════════════════════════

let _crStewardOrganizing = false;

async function crOrganizeStewardNow() {
  if (!currentRoom?.steward || !currentRoom?.id || _crStewardOrganizing) return;
  const roomId = currentRoom.id;
  const btn = document.getElementById('stewardOrganizeBtn');
  const resultEl = document.getElementById('stewardOrganizeResult');
  _crStewardOrganizing = true;
  if (btn) {
    btn.disabled = true;
    btn.textContent = '整理中…';
  }
  if (resultEl) {
    resultEl.dataset.roomId = String(roomId);
    resultEl.textContent = '正在整理生活记忆与事务日记…';
    resultEl.hidden = false;
  }
  try {
    const res = await fetch(`${API}/rooms/${encodeURIComponent(roomId)}/steward/organize`, {
      method: 'POST',
    });
    let data = {};
    try { data = await res.json(); } catch {}
    if (!res.ok) {
      const detail = data?.detail || data?.message || '整理失败，请稍后重试';
      if (resultEl && String(currentRoom?.id || '') === String(roomId)) {
        resultEl.textContent = detail;
        resultEl.hidden = false;
      }
      toast(detail);
      return;
    }
    const lifeText = data?.life_memory?.message || '已完成';
    const diaryText = data?.transaction_diary?.message || '已完成';
    const summary = `生活记忆：${lifeText}\n事务日记：${diaryText}`;
    if (resultEl && String(currentRoom?.id || '') === String(roomId)) {
      resultEl.textContent = summary;
      resultEl.hidden = false;
    }
    toast(data?.ok ? '整理已完成' : '整理未能完成，请查看提示');
  } catch (err) {
    const msg = err?.message || '网络异常，整理失败';
    if (resultEl && String(currentRoom?.id || '') === String(roomId)) {
      resultEl.textContent = msg;
      resultEl.hidden = false;
    }
    toast(msg);
  } finally {
    _crStewardOrganizing = false;
    if (btn) {
      btn.disabled = false;
      btn.textContent = '立即整理';
    }
  }
}

function crOpenStewardLife() {
  if (!currentRoom?.steward) return;
  openMemory(true);
}

function openMemory(life = false) {
  closeSidebar();
  const returnParams = new URLSearchParams(location.search);
  if (currentRoom?.id) returnParams.set('room', currentRoom.id);
  const returnTo = location.pathname + (returnParams.size ? '?' + returnParams : '');
  const query = life
    ? new URLSearchParams({ room: currentRoom.id, return: returnTo })
    : new URLSearchParams({ store: 'chatroom', return: returnTo });
  const url = (life ? '/life-memory?' : '/memory?') + query;
  if (window.parent !== window && typeof window.parent.openSubPage === 'function') {
    window.parent.openSubPage(url);
  } else {
    window.location.href = url;
  }
}

function closeMemory() {
  document.getElementById('memoryOverlay').classList.remove('active');
}

// 点击遮罩关闭记忆库
document.getElementById('memoryOverlay').addEventListener('click', (e) => {
  if (e.target.id === 'memoryOverlay') closeMemory();
});

function crFormatMemoryOccurrence(m) {
  if (m?.memory_time_label) return m.memory_time_label;
  const start = Number(m?.source_start_ts || 0);
  const end = Number(m?.source_end_ts || 0);
  const created = Number(m?.created_at || 0);
  const fmt = ts => new Date(ts * 1000).toLocaleString('zh-CN', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  });
  if (start > 0) {
    if (end > 0 && Math.abs(end - start) >= 60) {
      const sameDay = new Date(start * 1000).toDateString() === new Date(end * 1000).toDateString();
      const endText = sameDay
        ? new Date(end * 1000).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })
        : fmt(end);
      return `发生：${fmt(start)}-${endText}`;
    }
    return `发生：${fmt(start)}`;
  }
  return created > 0 ? `记录：${fmt(created)}` : '';
}

function restoreChatroomMemoryPosition(memId) {
  if (!memId) return;
  requestAnimationFrame(() => {
    const list = document.getElementById('memList');
    const item = list ? Array.from(list.querySelectorAll('.mem-item')).find(el => el.dataset.id === memId) : null;
    if (!item) return;
    item.scrollIntoView({ block: 'center', inline: 'nearest', behavior: 'auto' });
    item.classList.add('mem-return-focus');
    setTimeout(() => item.classList.remove('mem-return-focus'), 1200);
  });
}

function chatroomMemoryKind(m) {
  return ['daily','friend'].includes(m?.memory_kind) ? m.memory_kind : 'long_term';
}

function setChatroomMemoryKindFilter(kind) {
  chatroomMemoryKindFilter = kind || 'all';
  document.querySelectorAll('.memory-tab').forEach(btn => {
    const active = btn.dataset.kind === chatroomMemoryKindFilter;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-selected', active ? 'true' : 'false');
  });
  renderChatroomMemories();
}

function filterChatroomMemories() {
  renderChatroomMemories();
}

function renderChatroomMemories(focusMemId = '') {
  const memListEl = document.getElementById('memList');
  const countBadge = document.getElementById('memCountBadge');
  const query = (document.getElementById('memSearch')?.value || '').trim().toLowerCase();
  const all = Array.isArray(chatroomMemoryCache) ? chatroomMemoryCache : [];
  const kindFiltered = chatroomMemoryKindFilter === 'all'
    ? all
    : all.filter(m => chatroomMemoryKind(m) === chatroomMemoryKindFilter);
  const filtered = query
    ? kindFiltered.filter(m => {
      const kindLabel = m.memory_kind_label || (chatroomMemoryKind(m) === 'daily' ? '日常' : '长期重要');
      return String(m.content || '').toLowerCase().includes(query)
        || String(m.keywords || '').toLowerCase().includes(query)
        || kindLabel.includes(query);
    })
    : kindFiltered;
  const filterText = {daily:'日常',long_term:'长期重要',friend:'朋友记忆'}[chatroomMemoryKindFilter] || '';
  if (countBadge) {
    countBadge.textContent = `共 ${all.length} 条`
      + (filterText ? `，${filterText} ${kindFiltered.length} 条` : '')
      + ((query || filterText) ? `，当前显示 ${filtered.length} 条` : '');
  }
  if (!all.length) {
    memListEl.innerHTML = '<div class="mem-empty">暂无记忆，可手动添加或总结生成</div>';
    return;
  }
  if (!filtered.length) {
    memListEl.innerHTML = '<div class="mem-empty">没有匹配的记忆</div>';
    return;
  }
  memListEl.innerHTML = filtered.map(m => {
    const date = crFormatMemoryOccurrence(m);
    const kw = m.keywords ? `关键词: ${esc(m.keywords)}` : '';
    const hasSource = Number(m.source_count || 0) > 0;
    const curKind = chatroomMemoryKind(m);
    const kindLabel = m.memory_kind_label || (curKind === 'daily' ? '日常' : '长期重要');
    const kindClass = curKind === 'daily' ? 'daily' : 'long-term';
    const menuOpen = chatroomMemoryKindMenuId === m.id;
    const kindMenu = menuOpen ? `<div class="mem-kind-menu" onclick="event.stopPropagation()">
      <button class="${curKind === 'long_term' ? 'active' : ''}" onclick="selectChatroomMemoryKind('${m.id}','long_term',event)">长期重要</button>
      <button class="${curKind === 'daily' ? 'active' : ''}" onclick="selectChatroomMemoryKind('${m.id}','daily',event)">日常</button>
      <button class="${curKind === 'friend' ? 'active' : ''}" onclick="selectChatroomMemoryKind('${m.id}','friend',event)">朋友记忆</button>
    </div>` : '';
    const unresolved = Boolean(m.unresolved);
    const importance = m.importance == null
      ? ''
      : `<span class="mem-importance" title="重要程度">${Number(m.importance).toFixed(1)}</span>`;
    return `
      <div class="mem-item${unresolved ? ' mem-unresolved' : ''}" data-id="${m.id}">
        <div class="mem-head">
          <div class="mem-labels">
            <div class="mem-kind-wrap"><button class="mem-kind ${kindClass}" onclick="openChatroomMemoryKindMenu('${m.id}', event)" title="点击选择标签" aria-label="选择记忆标签">${esc(kindLabel)}</button>${kindMenu}</div>
            ${importance}
          </div>
          <div class="mem-actions">
            <button class="mem-pin${unresolved ? ' active' : ''}" onclick="toggleChatroomMemoryUnresolved('${m.id}')" title="${unresolved ? '取消未完成标记' : '标记为未完成'}">📌</button>
            ${hasSource ? `<button onclick="viewMemSource('${m.id}')" title="查看原文">📜</button>` : ''}
            <button onclick="editMemory('${m.id}')" title="编辑">✏️</button>
            <button class="del" onclick="deleteMemory('${m.id}')" title="删除">✕</button>
          </div>
        </div>
        <div class="mem-content">${esc(m.content)}</div>
        <div class="mem-meta">
          ${date ? `<span>${esc(date)}</span>` : ''}
          ${kw ? `<span>${kw}</span>` : ''}
        </div>
      </div>`;
  }).join('');
  restoreChatroomMemoryPosition(focusMemId);
}

async function loadMemories(focusMemId = '') {
  if (!currentRoom) return;
  const memListEl = document.getElementById('memList');
  try {
    const mems = await api(`/rooms/${currentRoom.id}/memories`);
    chatroomMemoryCache = Array.isArray(mems) ? mems : [];
    renderChatroomMemories(focusMemId);
  } catch (err) {
    chatroomMemoryCache = [];
    memListEl.innerHTML = `<div class="mem-empty">加载失败: ${err.message}</div>`;
  }
}

function showAddMemory() {
  if (!currentRoom) return;
  openChatroomMemoryEditor();
}

async function editMemory(memId) {
  if (!currentRoom) return;
  let mem = chatroomMemoryCache.find(m => m.id === memId);
  if (!mem) {
    try {
      const mems = await api(`/rooms/${currentRoom.id}/memories`);
      chatroomMemoryCache = Array.isArray(mems) ? mems : [];
      mem = chatroomMemoryCache.find(m => m.id === memId);
    } catch (err) { toast('加载记忆失败: ' + err.message); return; }
  }
  if (!mem) { toast('找不到该记忆'); return; }
  openChatroomMemoryEditor(mem);
}

function openChatroomMemoryEditor(mem = {}) {
  const roomId = currentRoom.id;
  chatroomMemoryKindMenuId = null;
  MemoryEditor.open({
    title: mem.id ? '编辑记忆' : '添加记忆',
    saveLabel: mem.id ? '保存修改' : '保存记忆',
    content: mem.content, keywords: mem.keywords, importance: mem.importance, kind: chatroomMemoryKind(mem),
    onSave: async data => {
      const body = { content: data.content, keywords: data.keywords, importance: data.importance, memory_kind: data.kind };
      const url = mem.id ? `/memories/${mem.id}` : `/rooms/${roomId}/memories`;
      const result = await api(url, { method: mem.id ? 'PUT' : 'POST', body: JSON.stringify(body) });
      if (result?.error || result?.ok === false) throw new Error(result.error || result.message || '保存失败');
      return result;
    },
    onSaved: result => {
      toast(mem.id ? '记忆已更新' : '记忆已添加');
      loadMemories(mem.id || result?.id || '');
    },
    onClose: () => restoreChatroomMemoryPosition(mem.id),
  });
}

async function deleteMemory(memId) {
  const confirmed = typeof aionConfirm === 'function'
    ? await aionConfirm('确定删除此记忆？', { title: '删除记忆', confirmText: '删除', danger: true })
    : confirm('确定删除此记忆？');
  if (!confirmed) return;
  await api(`/memories/${memId}`, { method: 'DELETE' });
  toast('已删除');
  loadMemories();
}

async function toggleChatroomMemoryUnresolved(memId) {
  try {
    const result = await api(`/memories/${memId}/unresolved`, { method: 'PATCH' });
    if (!result?.ok) {
      toast(result?.message || '切换未完成状态失败');
      return;
    }
    const mem = chatroomMemoryCache.find(item => item.id === memId);
    if (mem) mem.unresolved = result.unresolved;
    renderChatroomMemories(memId);
  } catch (err) {
    toast('切换未完成状态失败: ' + err.message);
  }
}

function openChatroomMemoryKindMenu(memId, event) {
  if (event) {
    event.preventDefault();
    event.stopPropagation();
  }
  chatroomMemoryKindMenuId = chatroomMemoryKindMenuId === memId ? null : memId;
  renderChatroomMemories(memId);
}

async function selectChatroomMemoryKind(memId, nextKind, event) {
  if (event) {
    event.preventDefault();
    event.stopPropagation();
  }
  const mem = chatroomMemoryCache.find(item => item.id === memId);
  if (!mem) return;
  if (chatroomMemoryKind(mem) === nextKind) {
    chatroomMemoryKindMenuId = null;
    renderChatroomMemories(memId);
    return;
  }
  const prevKind = mem.memory_kind;
  const prevLabel = mem.memory_kind_label;
  mem.memory_kind = nextKind;
  mem.memory_kind_label = {daily:'日常',long_term:'长期重要',friend:'朋友记忆'}[nextKind];
  chatroomMemoryKindMenuId = null;
  renderChatroomMemories(memId);
  try {
    const result = await api(`/memories/${memId}`, {
      method: 'PUT',
      body: JSON.stringify({ memory_kind: nextKind }),
    });
    if (result && result.error) throw new Error(result.error);
  } catch (err) {
    mem.memory_kind = prevKind;
    mem.memory_kind_label = prevLabel;
    renderChatroomMemories(memId);
    toast('切换记忆标签失败: ' + err.message);
  }
}

async function viewMemSourceLegacy(memId) {
  const overlay = document.getElementById('memSourceOverlay');
  const listEl = document.getElementById('memSourceList');
  overlay.style.display = 'block';
  listEl.innerHTML = '<div class="mem-empty">加载中...</div>';
  try {
    const result = await api(`/memories/${memId}/source`);
    if (!result.ok || !result.messages || !result.messages.length) {
      listEl.innerHTML = `<div class="mem-empty">${result.message || '没有找到原文记录'}</div>`;
      return;
    }
    listEl.innerHTML = result.messages.map(m => {
      const t = m.created_at ? new Date(m.created_at * 1000).toLocaleString('zh-CN', {month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'}) : '';
      return `<div style="margin-bottom:10px; padding:8px; background:var(--bubble-other); border-radius:8px;">
        <div style="font-size:12px; color:var(--text2); margin-bottom:4px;">
          <strong>${esc(m.name)}</strong> <span style="margin-left:6px;">${esc(t)}</span>
        </div>
        <div style="white-space:pre-wrap; word-break:break-word; font-size:13px;">${esc(m.content)}</div>
      </div>`;
    }).join('');
  } catch(e) {
    listEl.innerHTML = '<div class="mem-empty">加载失败</div>';
  }
}

async function viewMemSource(memId) {
  memSourceMemId = memId;
  memSourceMessages = [];
  const overlay = document.getElementById('memSourceOverlay');
  const listEl = document.getElementById('memSourceList');
  overlay.style.display = 'block';
  document.getElementById('memSourceSummary').textContent = '';
  listEl.innerHTML = '<div class="mem-empty">加载中...</div>';
  try {
    const result = await api(`/memories/${memId}/source`);
    if (!result.ok || !result.messages || !result.messages.length) {
      listEl.innerHTML = `<div class="mem-empty">${result.message || '没有找到原文记录'}</div>`;
      return;
    }
    memSourceMessages = result.messages.map(m => ({ ...m, selected: !!m.selected, recommended: !!m.recommended }));
    renderMemSourceSelection();
  } catch(e) {
    listEl.innerHTML = '<div class="mem-empty">加载失败</div>';
  }
}

function renderMemSourceSelection() {
  const listEl = document.getElementById('memSourceList');
  if (!memSourceMessages.length) {
    listEl.innerHTML = '<div class="mem-empty">没有找到原文记录</div>';
    return;
  }
  listEl.innerHTML = memSourceMessages.map((m, idx) => {
    const t = m.created_at ? new Date(m.created_at * 1000).toLocaleString('zh-CN', {month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'}) : '';
    const opacity = m.selected ? '1' : '0.42';
    const checked = m.selected ? 'checked' : '';
    return `<div style="margin-bottom:10px; padding:8px; background:var(--bubble-other); border-radius:8px; opacity:${opacity};">
      <div style="display:flex; gap:8px; align-items:flex-start;">
        <input type="checkbox" ${checked} onchange="toggleMemSourceMsg(${idx}, this.checked)" style="width:18px;height:18px;margin-top:2px;accent-color:var(--accent);flex-shrink:0;">
        <div style="flex:1;min-width:0;">
          <div style="font-size:12px; color:var(--text2); margin-bottom:4px;">
            <strong>${esc(m.name)}</strong> <span style="margin-left:6px;">${esc(t)}</span>
          </div>
          <div style="white-space:pre-wrap; word-break:break-word; font-size:13px;">${esc(m.content)}</div>
        </div>
      </div>
    </div>`;
  }).join('');
  updateMemSourceSummary();
}

function updateMemSourceSummary() {
  const total = memSourceMessages.length;
  const kept = memSourceMessages.filter(m => m.selected).length;
  document.getElementById('memSourceSummary').textContent = `将保留 ${kept}/${total} 条原文挂载到这条记忆；点击保存前不会写入数据库。`;
}

function toggleMemSourceMsg(index, checked) {
  if (!memSourceMessages[index]) return;
  memSourceMessages[index].selected = checked;
  renderMemSourceSelection();
}

function setMemSourceSelection(mode) {
  if (mode === 'all') memSourceMessages.forEach(m => m.selected = true);
  else if (mode === 'none') memSourceMessages.forEach(m => m.selected = false);
  else memSourceMessages.forEach(m => m.selected = !!m.recommended);
  renderMemSourceSelection();
}

async function saveMemSourceSelection() {
  if (!memSourceMemId) return;
  const selectedIds = memSourceMessages.filter(m => m.selected).map(m => m.id);
  if (!selectedIds.length) {
    const confirmed = typeof aionConfirm === 'function'
      ? await aionConfirm('你没有保留任何原文。保存后这条记忆将不再追溯原文，确定继续吗？', { title: '确认保存', confirmText: '继续保存' })
      : confirm('你没有保留任何原文。保存后这条记忆将不再追溯原文，确定继续吗？');
    if (!confirmed) return;
  }
  const btn = document.getElementById('memSourceSaveBtn');
  btn.disabled = true;
  btn.textContent = '保存中...';
  try {
    const result = await api(`/memories/${memSourceMemId}/source-selection`, {
      method: 'POST',
      body: JSON.stringify({ source_message_ids: selectedIds }),
    });
    if (!result.ok) {
      toast(result.message || '保存失败');
      return;
    }
    toast('原文筛选已保存');
    closeMemSource();
    loadMemories();
  } catch (e) {
    toast('保存失败: ' + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = '保存筛选';
  }
}

function closeMemSource() {
  document.getElementById('memSourceOverlay').style.display = 'none';
  memSourceMemId = null;
  memSourceMessages = [];
}

// 点击遮罩关闭设置
document.getElementById('settingsOverlay').addEventListener('click', (e) => {
  if (e.target.id === 'settingsOverlay') closeSettings();
});
['input', 'change'].forEach(eventName => {
  document.getElementById('settingsOverlay').addEventListener(eventName, e => {
    if (e.isTrusted && e.target?.matches('input,select,textarea')) crSettingsDirtyAt = Date.now();
  });
});

// ══════════════════════════════════════════════════
//  Connor 状态
// ══════════════════════════════════════════════════

// ══════════════════════════════════════════════════
//  侧栏
// ══════════════════════════════════════════════════

const sidebarMobile = window.matchMedia('(max-width: 700px)');
let desktopSidebarHidden = localStorage.getItem('aion_desktop_sidebar_hidden') === '1';

function syncSidebarToggle() {
  document.body.classList.toggle('desktop-sidebar-hidden', !sidebarMobile.matches && desktopSidebarHidden);
  const expanded = sidebarMobile.matches ? sidebar.classList.contains('open') : !desktopSidebarHidden;
  const label = expanded ? '收起聊天室列表' : '展开聊天室列表';
  if (menuBtn) {
    menuBtn.setAttribute('aria-expanded', String(expanded));
    menuBtn.setAttribute('aria-label', label);
    menuBtn.title = label;
  }
}

function toggleSidebar() {
  if (sidebarMobile.matches) {
    if (sidebar.classList.contains('open')) closeSidebar();
    else openSidebar();
    return;
  }
  desktopSidebarHidden = !desktopSidebarHidden;
  localStorage.setItem('aion_desktop_sidebar_hidden', desktopSidebarHidden ? '1' : '0');
  syncSidebarToggle();
}

function openSidebar() {
  sidebar.classList.add('open');
  backdrop.classList.add('active');
  syncSidebarToggle();
}

function closeSidebar() {
  sidebar.classList.remove('open');
  backdrop.classList.remove('active');
  syncSidebarToggle();
}

menuBtn.addEventListener('click', toggleSidebar);
backdrop.addEventListener('click', closeSidebar);
sidebarMobile.addEventListener('change', () => {
  closeSidebar();
  syncSidebarToggle();
});
syncSidebarToggle();

// ══════════════════════════════════════════════════
//  导航
// ══════════════════════════════════════════════════

function goHome() {
  if (window.parent !== window && typeof window.parent.navigateToHome === 'function') {
    window.parent.navigateToHome();
  } else {
    window.location.href = '/';
  }
}

function crOpenDiary() {
  const diaryUrl = '/rooms?return=%2Fchatroom';
  if (window.parent !== window && typeof window.parent.openSubPage === 'function') {
    window.parent.openSubPage(diaryUrl);
  } else {
    window.location.href = diaryUrl;
  }
}

function crOpenToyControls() {
  closeSidebar();
  if (window.parent !== window && typeof window.parent.openSubPage === 'function') {
    window.parent.openSubPage('/toys');
  } else {
    const returnTo = '/chatroom' + (currentRoom?.id ? '?room=' + encodeURIComponent(currentRoom.id) : '');
    window.location.href = '/chat?page=%2Ftoys&toyReturn=' + encodeURIComponent(returnTo);
  }
}

function renderEmptyChat() {
  const lumi = activeTab === 'connor_1v1';
  // 单聊列表里有新居民的窗口时，不再只写 Lumi。
  const who = rooms.some(room => crIsResident(crDirectPartner(room))) ? '' : 'Lumi ';
  roomTitleEl.textContent = lumi ? `${who}私聊` : '聊天室';
  currentRoom = null;
  crApplyRoomAccess();
  composer.style.display = 'none';
  updateHeaderActions();
  messagesEl.innerHTML = `
    <div class="empty-state">
      <div class="icon">💬</div>
      <div>${lumi ? `选择或创建一个${who ? ` ${who}` : ''}私聊窗口` : '选择或创建一个群聊开始吧'}</div>
    </div>`;
}

// ══════════════════════════════════════════════════
//  WebSocket 实时同步
// ══════════════════════════════════════════════════

function crApplySettingsSync(data) {
  const cfg = data?.config || null;
  const room = data?.room || null;
  const targetRoomId = data?.room_id || room?.id || null;
  const isCurrentRoom = !targetRoomId || targetRoomId === currentRoom?.id;
  if (cfg) {
    const wasTtsEnabled = crTtsEnabled;
    applyChatroomNames(cfg);
    if (isCurrentRoom) {
      chatroomModel = room?.aion_model || cfg.aion_model || chatroomModel;
      chatroomConnorModel = room?.connor_model || cfg.connor_model || chatroomConnorModel;
    }
    chatroomReplyOrder = cfg.reply_order || chatroomReplyOrder;
    crTtsEnabled = !!(cfg.tts_enabled ?? crTtsEnabled);
    crTtsAionVoice = cfg.tts_aion_voice ?? crTtsAionVoice;
    crTtsConnorVoice = cfg.tts_connor_voice ?? crTtsConnorVoice;
    if (wasTtsEnabled !== crTtsEnabled) {
      crTtsAcceptAfter = Date.now() / 1000;
      crTtsPlaybackActiveAt = crTtsAcceptAfter;
      if (!crTtsEnabled) crStopTTS();
    }
    crSendTTSState();
    crApplyAmbientVoiceConfig(cfg);
    updateHeaderActions();
  }
  if (room?.id) {
    const applied = crSyncRoomMembersState(room.id, room, {
      syncModelSelects: false,
      fullRoom: true,
      markMutation: true,
      refreshEffort: false,
      updateSnapshot: false,
    });
    if (applied) {
      crSaveSettingsSnapshot(room, cfg || crCurrentSettingsConfig());
      if (targetRoomId === currentRoom?.id && currentRoom.resident_direct && crSettingsDirtyAt
          && document.getElementById('settingsOverlay')?.classList.contains('active')) {
        // 有草稿时不重填整个表单，但线路显隐仍要跟随远端更新。
        const effort = document.getElementById('setAi302Effort');
        if (effort && cfg?.ai302_effort !== undefined) effort.dataset.windowEffort = cfg.ai302_effort || '';
        crModelEffort(false, currentRoom);
      }
    }
  } else if (currentRoom && cfg) {
    crSaveSettingsSnapshot(currentRoom, cfg);
  }
  if (document.getElementById('settingsOverlay').classList.contains('active')
      && !crSettingsDirtyAt
      && (!data?.room_id || data.room_id === currentRoom?.id)) {
    const viewRoom = (currentRoom?.id && (!room?.id || currentRoom.id === room.id)) ? currentRoom : room;
    crPopulateSettings(viewRoom, cfg || crCurrentSettingsConfig());
  }
  renderRoomList();
}

const crFinalMessageIds = new Set();
const crSseMessageIds = {};

function crApplyReceivedMessage(msg) {
  if (!currentRoom || !msg?.id || msg.room_id !== currentRoom.id) return;
  if (crSupportsOfflineCache(currentRoom) && !crIsResident(msg.sender)) {
    window.AionOfflineChat?.live('room:' + msg.room_id, currentRoom.title, msg);
  }
  crFinalMessageIds.add(msg.id);
  if (crFinalMessageIds.size > 500) crFinalMessageIds.delete(crFinalMessageIds.values().next().value);
  const old = crMessagesById[msg.id];
  const row = messagesEl.querySelector(`[data-msg-id="${msg.id}"]`);
  if (row?.classList.contains('ai-text-editing')) return;
  const streamRow = document.getElementById(`streaming-${msg.id}`);
  if (!row && !streamRow && !old && !isSending && !isAiChatting && !isReplyOnce
      && !messagesEl.querySelector('.message-row.user[data-local-echo="1"]')
      && typeof crHistoryPager !== 'undefined' && crHistoryPager?.onLiveMessageWhileInHistory()) {
    crMessageRevision++;
    return;
  }
  crMessagesById[msg.id] = msg;
  if (pendingStreamId === msg.id) {
    pendingStreamId = null;
    pendingStreamSender = null;
  }
  if (streamRow && streamingBubble?.closest('.message-row') === streamRow) {
    endStreamingBubble(msg);
  } else if (row || streamRow) {
    if (!streamRow && JSON.stringify(old) === JSON.stringify(msg)) return;
    crPaintMessageRow(msg, row || streamRow);
  } else if (!reconcileLocalUserEcho(msg)) appendMessage(msg);
  crMessageRevision++;
}

const crNativeMessages = window.NativeMessageSync?.create({
  read: () => window.NativeMessageSync.read(), target: () => currentRoom?.id, field: 'room_id',
  apply(event) {
    const msg = event.data;
    if (event.type === 'chatroom_msg_deleted') {
      if (msg.id) window.AionOfflineChat?.remove('room:' + msg.room_id, msg.id);
      delete crMessagesById[msg.id];
      crFinalMessageIds.add(msg.id);
      messagesEl.querySelector(`[data-msg-id="${msg.id}"]`)?.remove();
      document.getElementById(`streaming-${msg.id}`)?.remove();
      crMessageRevision++;
    } else crApplyReceivedMessage(msg);
  },
});
window.onAionNativeMessages = () => crNativeMessages?.drain();
window.resetAionNativeMessages = after => { crNativeMessages?.reset(); crNativeMessages?.drain(after); };

function crApplyReplayedSyncEvent(event) {
  // Historical message events may precede the snapshot already on screen.
  // Reconcile them with one fresh read after replay, never replay old edits
  // or deletes directly into the live view.
  if (!event?.type) return;
  if (event.type === 'chatroom_settings_updated') {
    crApplySettingsSync(event.data || {});
    return;
  }
  if (event.type === 'chatroom_room_created' || event.type === 'chatroom_room_updated'
      || event.type === 'chatroom_room_deleted') {
    loadRooms();
    return;
  }
  return event.type === 'chatroom_msg_created'
    || event.type === 'chatroom_msg_deleted'
    || event.type === 'chatroom_msg_updated';
}

// 实时事件与补读共用：把一条消息的最新内容或删除落到当前房间的界面上。
function crApplyUpdatedMessage(msg) {
  crMessagesById[msg.id] = msg;
  const row = document.querySelector(`[data-msg-id="${msg.id}"]`);
  if (row && !row.classList.contains('ai-text-editing')) {
    crPaintMessageRow(msg, row);
  }
}

function crApplyDeletedMessage(roomId, msgId) {
  if (msgId) window.AionOfflineChat?.remove('room:' + roomId, msgId);
  if (roomId !== currentRoom?.id) return;
  delete crMessagesById[msgId];
  document.querySelector(`[data-msg-id="${msgId}"]`)?.remove();
}

// 断线期间被改或删、但不在最新一页里的已显示消息（历史切片、往上翻过的旧消息）：逐条读服务端当前状态。
// 读失败就抛出，由补读保留游标、下次重来。
async function crResyncShownMessages(roomId, ids) {
  for (const id of ids) {
    for (let attempt = 0; ; attempt++) {
      if (currentRoom?.id !== roomId) return true; // 已离开：再进房间会读最新内容
      if (!crMessagesById[id] || crLatestPageIds.has(id)) break;
      const revision = crMessageRevision;
      const result = await api(`/rooms/${encodeURIComponent(roomId)}/messages/around/${encodeURIComponent(id)}?before_count=10&after_count=0`, { cache: 'no-store' });
      if (currentRoom?.id !== roomId) return true;
      if (revision !== crMessageRevision) {
        if (attempt >= 2) return false;
        continue;
      }
      if (result?.ok === false) {
        crApplyDeletedMessage(roomId, id);
      } else {
        const fresh = (result?.messages || []).find(m => m?.id === id);
        if (fresh && JSON.stringify(fresh) !== JSON.stringify(crMessagesById[id])) crApplyUpdatedMessage(fresh);
      }
      break;
    }
  }
  return true;
}

async function crReplaySyncOnce() {
  let after = Number(localStorage.getItem(CR_SYNC_SEQ_KEY) || 0);
  let refreshMessages = false;
  const roomId = currentRoom?.id || '';
  const touchedIds = new Set();
  for (let batch = 0; batch < 20; batch++) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 10000);
    let response;
    try {
      response = await fetch(`/api/sync/changes?after=${after}&limit=200`, { signal: controller.signal, cache: 'no-store' });
    } finally {
      clearTimeout(timer);
    }
    if (!response.ok) throw new Error(`sync HTTP ${response.status}`);
    const result = await response.json();
    if (result.reset_required) {
      refreshMessages = true;
      after = Number(result.latest_seq || 0);
      break;
    }
    const events = Array.isArray(result.events) ? result.events : [];
    events.forEach(event => {
      if (crApplyReplayedSyncEvent(event)) {
        refreshMessages = true;
        const msgId = event.data?.id;
        if (event.type !== 'chatroom_msg_created' && msgId && event.data?.room_id === roomId) touchedIds.add(msgId);
      }
      after = Math.max(after, Number(event.sync_seq || 0));
    });
    if (!result.has_more || !events.length) break;
  }
  if (refreshMessages && currentRoom) {
    // Start after replay: an earlier foreground request may have captured
    // the database before the events we just received.
    const refreshed = await refreshCurrentChatroomFromServer({ force: true });
    if (!refreshed) return;
    if (!await crResyncShownMessages(roomId, touchedIds)) return;
  }
  // Only advance the replay cursor after the missing changes are reconciled.
  // Live WS events cannot advance it past an offline gap.
  localStorage.setItem(CR_SYNC_SEQ_KEY, String(after));
}

async function crReconcileSyncEvents() {
  if (crSyncReplayPromise) {
    // 进行中的这次补读可能早于刚发生的断线，结束后再补一次。
    crSyncReplayAgain = true;
    return crSyncReplayPromise;
  }
  crSyncReplayPromise = (async () => {
    do {
      crSyncReplayAgain = false;
      // 这一轮失败只结束这一轮（游标不动）；期间登记过的再补一次照样执行。
      try { await crReplaySyncOnce(); }
      catch (e) { console.warn('[chatroom sync] reconcile failed:', e); }
    } while (crSyncReplayAgain);
  })().finally(() => { crSyncReplayPromise = null; });
  return crSyncReplayPromise;
}

function connectWS() {
  if (crWs && (crWs.readyState === WebSocket.OPEN || crWs.readyState === WebSocket.CONNECTING)) return;
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const ws = new WebSocket(`${proto}//${location.host}/ws`);
  crWs = ws;

  ws.onopen = () => {
    window.AionMessageNotifications?.initBaseline();
    ws.send(JSON.stringify({ type: 'register_client', client_id: crAmbientClientId }));
    crSendTTSState();
    ws.send(JSON.stringify({ type: 'ping' }));
    crReconcileSyncEvents();
    window.PersonaLabController?.syncActiveWindow?.();
    window.WindowTocUI?.refresh?.();
  };

  ws.onmessage = (e) => {
    if (crWs !== ws) return;
    try {
      const data = JSON.parse(e.data);
      window.AionMessageNotifications?.onLiveEvent(data);
      if (crNativeMessages?.observe(data) === false) return;
      if (data.type === 'generation_stopped') { _crControl.remoteStop(data.data); return; }
      if (data.type === 'skin_changed') { window.AionSkin?.apply(data.data, { broadcast: false }); return; }
      if (!_crControl.accepts(data)) return;
      if (data.data?.room_id === currentRoom?.id
          && ['chatroom_msg_created', 'chatroom_msg_updated', 'chatroom_msg_deleted'].includes(data.type)) {
        crMessageRevision++;
      }
      if (data.type === 'pong') return;
      if (data.type === 'persona_lab_notice') {
        window.dispatchEvent(new CustomEvent('aion:persona-lab-notice', { detail: data }));
        return;
      }

      if (data.type === 'proactive_companionship_changed') {
        crApplyProactiveCompanionshipStatus(data.data);
        return;
      }

      if (data.type === 'hug_pillow_command') {
        window.HugPillowAI?.handleCommandEvent(data.data);
        return;
      }

      if (data.type === 'tts_chunk' && data.data) {
        crEnqueueTTSChunk(data.data.msg_id, data.data.seq, data.data.url, data.data.created_at, data.data.target_client_id, data.data.text, data.data.expressive, data.data.parent_msg_id);
      }

      if (data.type === 'tts_cancel' && data.data) crCancelTTSMessage(data.data.msg_id);

      if (data.type === 'tts_done' && data.data) {
        crFinishTTSForMsg(data.data.msg_id, data.data.created_at, data.data.target_client_id);
      }

      if (data.type === 'memory_record' && data.data && !isSending && !isAiChatting) {
        crShowMemoryRecordHint(data.data.msg_id, data.data.content);
      }

      if (data.type === 'debug' && data.data) {
        crHandleDebug(data);
      }
      if (data.type === 'system_log') crAddSystemLog(data.data);

      if (data.type === 'chatroom_ai_status' && currentRoom) {
        const d = data.data || {};
        if (d.room_id === currentRoom.id) {
          updateTypingStatus(crName(d.sender || 'aion'), d.text || '处理中...');
        }
      }

      if (data.type === 'ambient_voice_listener' && data.data) {
        crAmbientApplyListenerState(data.data);
      }
      if (data.type === 'rps_updated' && data.data) window.AionRps?.onUpdate(data.data);
      if (data.type === 'cellar_updated') window.AionCellarBar?.onUpdate(data);
      if (data.type === 'window_toc_updated' || data.type === 'window_toc_backfill_status') {
        if (typeof window !== 'undefined') window.WindowTocUI?.onWsEvent?.(data);
      }

      if (data.type === 'chatroom_msg_created' && currentRoom) {
        const msg = data.data;
        if (msg.room_id === currentRoom.id) {
          if (document.getElementById('settingsOverlay')?.classList.contains('active')) {
            crSyncIntimacy(currentRoom.id);
          }
          if (msg.id && msg.sender) crRememberTTSMsgSender(msg.id, msg.sender);
          // 避免重复：流式回复本身已有 streaming 行；异步跟进消息即使还在发送中也要显示。
          crApplyReceivedMessage(msg);
        }
      }

      if (data.type === 'peer_dm_updated') window.onPeerDmUpdated?.();

      if (data.type === 'chatroom_song_gen_start') {
        crHandleSongGenStart(data.data || {});
      }

      if (data.type === 'chatroom_song_gen_done' || data.type === 'chatroom_song_gen_failed') {
        crDismissSongGenIndicator(data.data || {});
      }

      if (data.type === 'chatroom_msg_deleted' && data.data) {
        crApplyDeletedMessage(data.data.room_id, data.data.id);
      }

      if (data.type === 'chatroom_msg_updated' && currentRoom) {
        const msg = data.data;
        if (msg.room_id === currentRoom.id) crApplyUpdatedMessage(msg);
      }

      if (data.type === 'kitchen_changed') window.KitchenCards?.refresh();

      if (data.type === 'chatroom_settings_updated' && data.data) {
        crApplySettingsSync(data.data);
      }

      if (data.type === 'wish_updated' && data.data) {
        document.querySelectorAll('.wish-fulfill-card').forEach(card => {
          if (card.dataset.wishId === data.data.id) crApplyWishCardStatus(card, data.data.status || 'active');
        });
      }

      if (data.type === 'chatroom_room_created' || data.type === 'chatroom_room_deleted' || data.type === 'residents_changed') {
        // 居民改名、停用或重新入住：重读房间列表，成员名字跟着更新。
        if (data.type === 'chatroom_room_deleted' && data.data?.id) window.AionOfflineChat?.remove('room:' + data.data.id);
        loadRooms();
      } else if (data.type === 'chatroom_anonymous_revealed' && data.data) {
        if (currentRoom?.id === data.data.room_id) {
          if (data.data.group_options) currentRoom.group_options = data.data.group_options;
          if (typeof window !== 'undefined') window.GroupChatUpgrade?.syncRoomBanner?.(currentRoom);
          selectRoom(currentRoom.id);
        }
      } else if (data.type === 'chatroom_room_updated' && data.data) {
        const applied = crSyncRoomMembersState(data.data.id, data.data, {
          syncModelSelects: false,
          fullRoom: true,
          markMutation: true,
        });
        if (applied && currentRoom?.id === data.data.id
            && document.getElementById('settingsOverlay')?.classList.contains('active')
            && !crSettingsDirtyAt) {
          const crossToggle = document.getElementById('setIncludeCrossMessages');
          if (crossToggle) crossToggle.checked = currentRoom.include_cross_messages !== false;
          const peerDmToggle = document.getElementById('setIncludePeerDm');
          if (peerDmToggle) {
            peerDmToggle.checked = typeof currentRoom.include_peer_dm === 'boolean'
              ? currentRoom.include_peer_dm
              : currentRoom.include_cross_messages !== false;
          }
          if (typeof window !== 'undefined') window.GroupChatUpgrade?.renderGroupSettings?.(currentRoom);
        }
        renderRoomList();
      }

      // 音乐广播（来自 WS broadcast）— 仅在非发送状态下处理（发送时 SSE 已处理）
      if (data.type === 'music' && data.data && !isSending && !isAiChatting) {
        const d = data.data;
        if (d.msg_id && d.cards) {
          crMusicCards[d.msg_id] = d.cards;
          crRenderMusicCards(d.msg_id);
          scrollToBottom();
          if (d.autoplay && d.cards.length) crPlayMusicOnline(d.cards[0].id);
        }
      }

      // 玩具指令广播
      if (data.type === 'toy_command' && data.data) {
        crHandleToyCommand(data.data);
      }

      // Connor 钱包余额变动 → 自动刷新钱包面板
      if (data.type === 'connor_wallet_update') {
        if (document.getElementById('crWalletPanelOverlay').classList.contains('show')) {
          crOpenWalletPanel();
        }
      }
    } catch {}
  };

  ws.onclose = () => {
    if (crWs !== ws) return;
    _ttsEngine.connectionLost();
    crWs = null;
    setTimeout(connectWS, 3000);
  };
  ws.onerror = () => ws.close();
}

document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible') crReconcileSyncEvents();
});

// ══════════════════════════════════════════════════
//  图片上传 & 预览 & 查看器
// ══════════════════════════════════════════════════

function crLuckinOrderStatusHtml(data) {
  const code = data && data.take_meal_code ? String(data.take_meal_code) : "";
  const takeOrderId = data && data.take_order_id ? String(data.take_order_id) : "";
  const status = data && data.order_status_name
    ? String(data.order_status_name)
    : (data && data.order_status !== undefined && data.order_status !== null ? `状态 ${data.order_status}` : "");
  const time = data && (data.take_meal_time || data.about_time) ? String(data.take_meal_time || data.about_time) : "";
  if (code) {
    const orderLine = takeOrderId ? `<div style="font-size:11px;color:rgba(255,255,255,.58);margin-top:3px">取餐序号：${esc(takeOrderId)}</div>` : "";
    const statusLine = status ? `<div style="font-size:11px;color:rgba(255,255,255,.58);margin-top:3px">${esc(status)}</div>` : "";
    return `<div style="font-size:13px;color:#fff;margin-top:8px">取餐码：<b style="font-size:18px;letter-spacing:.5px">${esc(code)}</b></div>${orderLine}${statusLine}`;
  }
  const main = status ? `当前状态：${status}` : "暂时还没有取餐码";
  const hint = time ? `预计：${time}` : "支付后稍等再查一次";
  return `<div style="font-size:12px;color:rgba(255,255,255,.72);margin-top:8px;line-height:1.35">${esc(main)}</div><div style="font-size:11px;color:rgba(255,255,255,.52);margin-top:3px">${esc(hint)}</div>`;
}

async function crQueryLuckinOrderStatus(btn) {
  const orderId = btn?.dataset?.orderId || "";
  const card = btn?.closest('.luckin-pay-card');
  const statusEl = card?.querySelector('.luckin-order-status');
  if (!orderId || !statusEl) return;
  const oldText = btn.textContent || "查询取餐码";
  btn.disabled = true;
  btn.textContent = "查询中...";
  statusEl.innerHTML = '<div style="font-size:12px;color:rgba(255,255,255,.72);margin-top:8px">正在查询订单状态...</div>';
  try {
    const res = await fetch(`${API}/luckin/order/${encodeURIComponent(orderId)}`);
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.error) throw new Error(data.detail || data.error || "查询失败");
    statusEl.innerHTML = crLuckinOrderStatusHtml(data);
  } catch (err) {
    statusEl.innerHTML = `<div style="font-size:12px;color:#ffd1d1;margin-top:8px;line-height:1.35">${esc(err.message || "查询失败")}</div>`;
  } finally {
    btn.disabled = false;
    btn.textContent = oldText;
  }
}

function buildLuckinPaymentCard(item) {
  const title = esc(item.title || "瑞幸咖啡订单");
  const shop = item.shop ? `<div style="font-size:12px;color:rgba(255,255,255,.72);margin-top:2px">${esc(item.shop)}</div>` : "";
  const address = item.address ? `<div style="font-size:12px;color:rgba(255,255,255,.6);margin-top:2px;line-height:1.35">${esc(item.address)}</div>` : "";
  const amount = item.amount ? `<div style="font-size:13px;color:#fff;margin-top:6px">待支付：${esc(item.amount)}</div>` : "";
  const orderId = item.order_id ? `<div style="font-size:11px;color:rgba(255,255,255,.55);margin-top:2px">订单号：${esc(item.order_id)}</div>` : "";
  const hasSpecWarning = /未匹配|切换失败/.test(item.note || "");
  const noteLabel = hasSpecWarning ? "规格提醒" : "备注";
  const noteColor = hasSpecWarning ? "#ffe1a8" : "rgba(255,255,255,.66)";
  const note = item.note ? `<div style="font-size:11px;color:${noteColor};margin-top:6px;line-height:1.35">${noteLabel}：${esc(item.note)}</div>` : "";
  const qrUrl = item.qr_url || item.url || "";
  const qr = qrUrl ? `<img src="${esc(qrUrl)}" onclick="openImageViewer(this.src)" style="width:168px;max-width:100%;border-radius:8px;background:#fff;padding:8px;display:block;margin:10px auto 6px;cursor:pointer">` : "";
  const payUrl = item.pay_url || "";
  const payButton = payUrl ? `<a href="${esc(payUrl)}" target="_blank" rel="noopener" style="display:inline-flex;align-items:center;justify-content:center;padding:7px 12px;border-radius:999px;background:rgba(255,255,255,.16);color:#fff;text-decoration:none;font-size:13px">打开支付页</a>` : "";
  const queryButton = item.order_id ? `<button type="button" data-order-id="${esc(item.order_id)}" onclick="crQueryLuckinOrderStatus(this)" style="border:none;display:inline-flex;align-items:center;justify-content:center;padding:7px 12px;border-radius:999px;background:rgba(75,210,176,.24);color:#fff;font-size:13px;cursor:pointer">查询取餐码</button>` : "";
  const buttons = payButton || queryButton ? `<div style="display:flex;gap:8px;flex-wrap:wrap;justify-content:center;margin-top:8px">${payButton}${queryButton}</div>` : "";
  return `<div class="luckin-pay-card" style="margin-top:8px;padding:12px;border:1px solid rgba(75,210,176,.45);background:rgba(16,86,76,.42);border-radius:10px;max-width:260px">
    <div style="font-weight:700;color:#fff">瑞幸订单 · 扫码确认支付</div>
    <div style="font-size:13px;color:#fff;margin-top:4px">${title}</div>
    ${shop}${address}${amount}${orderId}${note}${qr}<div class="luckin-order-status"></div>${buttons}
  </div>`;
}

function crEscJsSingle(s) {
  return String(s || '').replace(/\\/g, '\\\\').replace(/'/g, "\\'").replace(/\r/g, '').replace(/\n/g, '\\n');
}

const CR_WISH_FULFILLMENT_MARK_RE = /\u2063wish_fulfillment:([A-Za-z0-9_-]+)\u2063/;

function crStripWishFulfillmentMarker(text) {
  return String(text || '').replace(CR_WISH_FULFILLMENT_MARK_RE, '');
}

function crWishFulfillmentFromContent(text) {
  const raw = String(text || '');
  const marker = raw.match(CR_WISH_FULFILLMENT_MARK_RE);
  if (!marker) return null;
  const clean = crStripWishFulfillmentMarker(raw).trim();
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

function crWithWishFallbackAttachments(message) {
  const atts = Array.isArray(message?.attachments) ? message.attachments : [];
  if (atts.some(item => item && typeof item === 'object' && item.type === 'wish_fulfillment')) return atts;
  const fallback = crWishFulfillmentFromContent(message?.content || '');
  return fallback ? [...atts, fallback] : atts;
}

function crWishCardStatusLabel(status) {
  return status === 'fulfilled' ? '已完成' : '池中';
}

function crApplyWishCardStatus(card, status) {
  const next = status === 'fulfilled' ? 'fulfilled' : 'active';
  card.dataset.status = next;
  const stateEl = card.querySelector('.wish-card-state');
  if (stateEl) stateEl.textContent = crWishCardStatusLabel(next);
  const hint = card.querySelector('.wish-card-hint');
  if (hint) hint.textContent = next === 'fulfilled' ? '愿望已标记完成' : '愿望已放回池中';
  card.querySelectorAll('[data-wish-action]').forEach(btn => {
    const action = btn.dataset.wishAction;
    btn.disabled = (action === next);
  });
}

async function crSetWishCardStatus(btn, wishId, status) {
  const card = btn?.closest('.wish-fulfill-card');
  if (!wishId || !card) return;
  if (status === 'active') {
    const hint = card.querySelector('.wish-card-hint');
    if (hint) hint.textContent = card.dataset.status === 'fulfilled' ? '愿望已经完成，记录保持不变' : '愿望还在池中';
    toast('愿望仍在池中');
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
      if (item.dataset.wishId === wishId) crApplyWishCardStatus(item, updated.status || status);
    });
    toast(status === 'fulfilled' ? '愿望已完成' : '愿望已放回池中');
  } catch (e) {
    if (hint) hint.textContent = '更新失败，稍后再试';
    buttons.forEach(item => { item.disabled = false; });
    toast('更新失败');
  }
}

function crBuildWishFulfillmentCard(item) {
  const wishId = String(item.wish_id || '');
  const status = item.status === 'fulfilled' ? 'fulfilled' : 'active';
  const idArg = crEscJsSingle(wishId);
  const activeDisabled = '';
  const fulfilledDisabled = status === 'fulfilled' ? ' disabled' : '';
  const authorName = esc(item.author_name || '许愿者');
  const content = esc(item.content || crStripWishFulfillmentMarker(item.message || ''));
  return `<div class="wish-fulfill-card" data-wish-id="${esc(wishId)}" data-status="${status}">
    <div class="wish-card-head">
      <span>许愿池愿望</span>
      <span class="wish-card-state">${crWishCardStatusLabel(status)}</span>
    </div>
    <div class="wish-card-from">来自【${authorName}】</div>
    <div class="wish-card-content">${content}</div>
    <div class="wish-card-actions">
      <button type="button" data-wish-action="active" onclick="crSetWishCardStatus(this,'${idArg}','active')"${activeDisabled}>放回池中</button>
      <button type="button" data-wish-action="fulfilled" onclick="crSetWishCardStatus(this,'${idArg}','fulfilled')"${fulfilledDisabled}>已完成</button>
    </div>
    <div class="wish-card-hint"></div>
  </div>`;
}

const crGeneratedSongPlayerStore = {};
let crGeneratedSongPlayerSeq = 0;
let crGeneratedSongAudio = null;
let crGeneratedSongProgressFrame = null;

function crRegisterGeneratedSongItem(item) {
  const key = `cr_song_${Date.now()}_${crGeneratedSongPlayerSeq++}`;
  crGeneratedSongPlayerStore[key] = item || {};
  return key;
}

function crExtractGeneratedSongLyrics(item) {
  const direct = (item && item.lyrics) ? String(item.lyrics).trim() : '';
  if (direct) return direct;
  const prompt = (item && item.prompt) ? String(item.prompt) : '';
  const match = prompt.match(/^\s*Lyrics\s*:\s*([\s\S]+)$/im);
  if (match && match[1].trim()) return match[1].trim();
  const desc = (item && item.description) ? String(item.description).trim() : '';
  return desc || '';
}

function crFormatGeneratedSongTime(seconds) {
  const sec = Number.isFinite(seconds) && seconds > 0 ? seconds : 0;
  const m = Math.floor(sec / 60);
  const s = Math.floor(sec % 60);
  return `${m}:${String(s).padStart(2, '0')}`;
}

function crCloseGeneratedSongPlayer() {
  if (crGeneratedSongAudio && window.MusicPresence) MusicPresence.stop(crGeneratedSongAudio);
  if (crGeneratedSongProgressFrame) {
    cancelAnimationFrame(crGeneratedSongProgressFrame);
    crGeneratedSongProgressFrame = null;
  }
  if (crGeneratedSongAudio) {
    crGeneratedSongAudio.pause();
    crGeneratedSongAudio.src = '';
    crGeneratedSongAudio = null;
  }
  const overlay = document.getElementById('crGeneratedSongPlayerOverlay');
  if (overlay) overlay.remove();
}

function crOpenGeneratedSongPlayer(key) {
  const item = crGeneratedSongPlayerStore[key];
  if (!item || !item.url) return;
  crCloseGeneratedSongPlayer();

  const title = item.title || 'AI 生成歌曲';
  const model = item.model || 'lyria-3-pro-preview';
  const lyrics = crExtractGeneratedSongLyrics(item);
  const overlay = document.createElement('div');
  overlay.id = 'crGeneratedSongPlayerOverlay';
  overlay.className = 'song-player-overlay';
  overlay.innerHTML = `
    <div class="song-player-sheet" role="dialog" aria-modal="true" aria-label="歌曲播放器">
      <button class="song-player-close" type="button" aria-label="关闭">×</button>
      <div class="song-player-head">
        <div class="song-player-cover" aria-hidden="true"><span></span></div>
        <div class="song-player-info">
          <div class="song-player-kicker">Generated Song</div>
          <div class="song-player-title">${esc(title)}</div>
          <div class="song-player-meta">${esc(model)}</div>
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
      <div class="song-player-lyrics">${lyrics ? esc(lyrics) : '<span class="song-player-empty">暂无歌词</span>'}</div>
    </div>
  `;
  overlay.addEventListener('click', (e) => {
    if (e.target === overlay) crCloseGeneratedSongPlayer();
  });
  document.body.appendChild(overlay);
  requestAnimationFrame(() => overlay.classList.add('active'));

  const audio = new Audio(item.url);
  crGeneratedSongAudio = audio;
  if (window.MusicPresence) {
    MusicPresence.bind(audio, () => ({ source: 'chatroom_generated', title, artist: '', trackId: '' }));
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
    durationEl.textContent = crFormatGeneratedSongTime(duration);
    currentEl.textContent = crFormatGeneratedSongTime(current);
  }

  function stopProgressLoop() {
    if (crGeneratedSongProgressFrame) {
      cancelAnimationFrame(crGeneratedSongProgressFrame);
      crGeneratedSongProgressFrame = null;
    }
  }

  function startProgressLoop() {
    stopProgressLoop();
    const tick = () => {
      updateProgress();
      if (crGeneratedSongAudio === audio && !audio.paused && !audio.ended) {
        crGeneratedSongProgressFrame = requestAnimationFrame(tick);
      }
    };
    crGeneratedSongProgressFrame = requestAnimationFrame(tick);
  }

  overlay.querySelector('.song-player-close')?.addEventListener('click', crCloseGeneratedSongPlayer);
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

function crBuildGeneratedSongCard(item) {
  const key = crRegisterGeneratedSongItem(item);
  const keyArg = crEscJsSingle(key);
  const url = esc(item.url || '');
  const title = esc(item.title || 'AI 生成歌曲');
  const model = esc(item.model || 'lyria-3-pro-preview');
  const mime = esc(item.mime_type || 'audio/mpeg');
  return `<div class="generated-song-card" data-song-key="${esc(key)}">
    <div class="generated-song-main">
      <div class="generated-song-icon" aria-hidden="true"><span></span></div>
      <div class="generated-song-copy">
        <div class="generated-song-title">${title}</div>
        <div class="generated-song-meta">${model}</div>
      </div>
    </div>
    <div class="generated-song-actions">
      <button type="button" class="generated-song-open" onclick="crOpenGeneratedSongPlayer('${keyArg}')">打开播放器</button>
      <audio controls preload="metadata" src="${url}" type="${mime}"></audio>
    </div>
  </div>`;
}

function buildDateSummaryCard(item) {
  const title = esc(item.title || '约会');
  const summary = esc(item.summary || '');
  return `<div class="date-summary-card">
    <div class="date-summary-kicker">刚刚完成了约会</div>
    <div class="date-summary-title">${title}</div>
    ${summary ? `<div class="date-summary-text">${summary}</div>` : ''}
  </div>`;
}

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
    saveImage(url).catch(() => toast('保存图片失败，请重试'));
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

function saveImage(url) {
  return window.AionImageViewer.saveOriginal(url, { fromChatShell: true });
}

function crSafeHttpUrl(value) {
  try {
    const url = new URL(value || '', window.location.href);
    return (url.protocol === 'http:' || url.protocol === 'https:') ? url.href : '';
  } catch (e) {
    return '';
  }
}

function crGetExternalLinkBridge() {
  try { if (window.AionExternal) return window.AionExternal; } catch (e) {}
  try { if (window.parent && window.parent.AionExternal) return window.parent.AionExternal; } catch (e) {}
  try { if (window.top && window.top.AionExternal) return window.top.AionExternal; } catch (e) {}
  return null;
}

function crOpenExternalLink(event, href) {
  const url = crSafeHttpUrl(href);
  if (!url) return true;
  const bridge = crGetExternalLinkBridge();
  if (!bridge || typeof bridge.open !== 'function') return true;
  if (event && typeof event.preventDefault === 'function') event.preventDefault();
  bridge.open(url);
  return false;
}

function crBuildLinkPreviewCard(item) {
  if (item?.xhs && window.XhsShareCard) return window.XhsShareCard.render(item);
  const href = crSafeHttpUrl(item?.url || '');
  if (!href) return '';
  let host = '';
  try { host = new URL(href).hostname.replace(/^www\./, ''); } catch (e) {}
  const title = esc(item.title || item.site_name || host || href);
  const description = esc(item.description || '');
  const source = esc(item.site_name || host || '网页链接');
  const image = crSafeHttpUrl(item.image || '');
  const favicon = crSafeHttpUrl(item.favicon || '');
  const thumb = image
    ? `<img class="link-preview-thumb-img" src="${esc(image)}" alt="" loading="lazy">`
    : `<div class="link-preview-thumb-placeholder">URL</div>`;
  const icon = favicon ? `<img class="link-preview-favicon" src="${esc(favicon)}" alt="" loading="lazy">` : '';
  const hrefArg = crEscJsSingle(href);
  return `<a class="link-preview-card" href="${esc(href)}" target="_blank" rel="noopener noreferrer" onclick="return crOpenExternalLink(event,'${hrefArg}')">
    <span class="link-preview-thumb">${thumb}</span>
    <span class="link-preview-body">
      <span class="link-preview-title">${title}</span>
      ${description ? `<span class="link-preview-desc">${description}</span>` : ''}
      <span class="link-preview-source">${icon}${source}</span>
    </span>
  </a>`;
}

function renderAttachments(atts, options = {}) {
  if (!atts || !atts.length) return '';
  let html = '';
  const images = [];
  let musicHtml = '';
  let wishHtml = '';
  atts.forEach(item => {
    const url = typeof item === 'string' ? item : (item.url || '');
    const type = (typeof item === 'object' && item.type) || '';
    if (type === 'expressive_voice') {
      html += window.ExpressiveVoice?.render(item) || '';
    } else if (type === 'luckin_payment') {
      html += buildLuckinPaymentCard(item);
    } else if (type === 'lounge_visit_report' && window.LoungeVisitUI) {
      const inbound = item.direction === 'inbound';
      const status = String(item.status || 'completed');
      const title = esc(window.LoungeVisitUI.reportTitle(
        String(options.actorName || 'AI'), String(item.partner_name || '朋友'),
        inbound ? 'inbound' : 'outbound', status,
      ));
      const summary = esc(String(item.summary || '这次会面已经结束。'));
      const meta = esc(window.LoungeVisitUI.reportMeta(
        status, item.turn_count, item.reason,
      ));
      html += `<section class="lounge-report-card ${inbound ? 'inbound' : 'outbound'}"><div class="lounge-report-kicker">${title}</div><p>${summary}</p><small>${meta}</small></section>`;
    } else if (type === 'lounge_visit_report') {
      const inbound = item.direction === 'inbound';
      const actorName = esc(String(options.actorName || 'AI'));
      const partner = esc(String(item.partner_name || '朋友'));
      const title = inbound
        ? `${actorName}刚刚接待了访客${partner}。`
        : `${actorName}刚刚去${partner}那里串门回来了。`;
      const summary = esc(String(item.summary || '这次会面已经结束。'));
      const turns = Math.max(0, Number(item.turn_count) || 0);
      html += `<section class="lounge-report-card ${inbound ? 'inbound' : 'outbound'}"><div class="lounge-report-kicker">${title}</div><p>${summary}</p><small>共聊了 ${turns} 回合</small></section>`;
    } else if (type === 'date_summary') {
      html += buildDateSummaryCard(item);
    } else if (type === 'link_preview') {
      html += crBuildLinkPreviewCard(item);
    } else if (type === 'web_card') {
      if (window.ChatWebCards) html += window.ChatWebCards.render([item]);
    } else if (type === 'wish_fulfillment') {
      wishHtml += crBuildWishFulfillmentCard(item);
    } else if (type === 'music') {
      musicHtml += crBuildMusicCardHtml(item);
    } else if (type === 'generated_song') {
      html += crBuildGeneratedSongCard(item);
    } else if (type === 'toy') {
      return;
    } else if (type === 'voice') {
      const dur = item.duration || 0;
      const durStr = dur < 60 ? `${Math.round(dur)}"` : `${Math.floor(dur/60)}'${Math.round(dur%60)}"`;
      const waveBars = Array.from({length: 6}, () => `<span style="height:${4 + Math.random()*14}px"></span>`).join('');
      html += '<div class="voice-wrapper">';
      html += `<div class="voice-bubble" onclick="crPlayVoice(this,'${esc(url)}')" ${window.VoiceFavoriteAction?.attributes(item.url, 'chatroom') || ''}>
        <span class="vb-play">▶</span>
        <span class="vb-wave">${waveBars}</span>
        <span class="vb-dur">${durStr}</span>
      </div>`;
      if (item.transcript) html += `<div class="vb-transcript">${esc(item.transcript)}</div>`;
      html += '</div>';
    } else if (window.ChatDocumentAttachments?.isDocumentItem(item)) {
      html += window.ChatDocumentAttachments.renderMessageCard(item);
    } else if (url) {
      if (/\.(mp4|webm|mov)(?:[?#].*)?$/i.test(url)) {
        html += window.renderDelegationVideoPreview?.(url, esc) ||
          `<video src="${esc(url)}" controls preload="metadata" playsinline></video>`;
      } else if (/\.(mp3|wav|m4a|aac|ogg)(?:[?#].*)?$/i.test(url)) {
        html += `<audio src="${esc(url)}" controls preload="metadata"></audio>`;
      } else {
        if (!images.length) html += '<!--chat-images-->';
        images.push(`<img ${ChatImagePreview.attributes(url)} ${imageInteractionAttrs()}>`);
      }
    }
  });
  const musicBlock = musicHtml ? '<div class="music-cards-container">' + musicHtml + '</div>' : '';
  const wishBlock = wishHtml || '';
  if (images.length) html = html.replace('<!--chat-images-->', ChatImagePreview.group(images));
  const mediaBlock = html ? '<div class="msg-media">' + html + '</div>' : '';
  return musicBlock + wishBlock + mediaBlock + (window.KitchenCards?.render(atts) || '');
}

async function handleChatroomFileSelect(input) {
  const files = Array.from(input.files);
  input.value = '';
  for (const file of files) {
    try {
      await ChatImageUpload.add(`${API}/upload`, file, pendingAttachments, renderPreview, !!currentRoom?.steward);
    } catch (err) {
      toast(err.message);
    }
  }
}

function renderPreview() {
  const area = document.getElementById('previewArea');
  if (!pendingAttachments.length) { area.className = 'preview-area'; area.innerHTML = ''; return; }
  area.className = 'preview-area has-files';
  area.innerHTML = pendingAttachments.map((a, i) => {
    if (window.ChatDocumentAttachments?.isDocumentItem(a)) {
      return window.ChatDocumentAttachments.renderPendingCard(a, i, 'removeChatroomAttachment');
    }
    const isVideo = String(a.type || '').startsWith('video/') || /\.(mp4|webm|mov)(?:[?#].*)?$/i.test(a.url || '');
    const src = esc(a.previewUrl || a.url || '');
    const media = isVideo
      ? `<video src="${src}" muted preload="metadata" playsinline></video>`
      : `<img src="${src}">`;
    const status = a.uploading ? `<span style="position:absolute;bottom:0;left:0;right:0;background:#000a;color:white;font-size:11px;text-align:center" role="status">${esc(a.status)}</span>` : '';
    return `<div class="preview-item">${media}${status}<button class="preview-remove" onclick="removeChatroomAttachment(${i})">✕</button></div>`;
  }).join('');
}

function removeChatroomAttachment(i) {
  ChatImageUpload.release(pendingAttachments[i]);
  pendingAttachments.splice(i, 1);
  renderPreview();
}

function openImageViewer(src, img) {
  const group = img?.closest('.chat-image-group');
  const images = group ? [...group.querySelectorAll('img')] : [];
  window.AionImageViewer.open(images.length ? images.map(ChatImagePreview.original) : [src], Math.max(0, images.indexOf(img)), {
    onSave: saveImage, onLongPress: showImageSaveMenu,
  });
}

function closeImageViewer() {
  window.AionImageViewer.close();
}

// 文件选择绑定
document.getElementById('fileInput').addEventListener('change', function() {
  handleChatroomFileSelect(this);
});

// 拖入附件上传（图片/视频/文档）
window.ChatDocumentAttachments?.bindDropZone(
  document.querySelector('.main') || document.body,
  async (files) => {
    for (const file of files) {
      try {
        await ChatImageUpload.add(`${API}/upload`, file, pendingAttachments, renderPreview, !!currentRoom?.steward);
      } catch (err) {
        toast(err.message);
      }
    }
  }
);

// 粘贴图片
inputEl.addEventListener('paste', async (e) => {
  const items = e.clipboardData && e.clipboardData.items;
  if (!items) return;
  const files = Array.from(items).filter(item => item.type.startsWith('image/')).map(item => item.getAsFile()).filter(Boolean);
  if (files.length) e.preventDefault();
  for (const file of files) {
    try {
      await ChatImageUpload.add(`${API}/upload`, file, pendingAttachments, renderPreview, !!currentRoom?.steward);
    } catch (err) {
      toast(err.message);
    }
  }
});

// ESC 关闭图片查看器
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') closeImageViewer();
});

// ══════════════════════════════════════════════════
//  转义
// ══════════════════════════════════════════════════

function esc(str) {
  if (!str) return '';
  const div = document.createElement('div');
  div.textContent = str;
  return div.innerHTML;
}

function crRenderInnerMonologues(html) {
  return String(html || '').replace(/[\[【]心里嘀咕[：:]\s*([^\]】]+?)[\]】]/g, (_, content) =>
    `<span class="inner-monologue">${content.trim()}</span>`
  );
}

function crInnerMonologueText(s) {
  const match = String(s || '').match(/^\s*[\[【]心里嘀咕[：:]\s*([^\]】]+?)[\]】]\s*$/);
  return match ? match[1].trim() : null;
}

function crRenderMessagePart(p, fmt) {
  const monologue = crInnerMonologueText(p);
  if (monologue !== null) return `<div class="inner-monologue-line">${esc(monologue)}</div>`;
  return `<div class="bubble">${fmt(p)}</div>`;
}

/** 渲染 [转账给XXX：N元] 或 [转账：N元] 为微信风格转账卡片 */
function renderTransferCards(html) {
  const transferRe = /\[\u8f6c\u8d26(?:\u7ed9([^\uff1a:]+?))?[\uff1a:]\s*(-?\d+(?:\.\d+)?)\s*\u5143\]/g;
  return html.replace(transferRe, (match, recipient, amount) => {
    const val = parseFloat(amount);
    const isNeg = val < 0;
    const absVal = Math.abs(val);
    const targetName = recipient ? recipient.trim() : '';
    if (isNeg) {
      return `<div class="transfer-card deduct"><div class="transfer-card-icon-wrap"><svg viewBox="0 0 40 40" width="28" height="28"><circle cx="20" cy="20" r="18" fill="none" stroke="#fff" stroke-width="2.5"/><line x1="14" y1="14" x2="26" y2="26" stroke="#fff" stroke-width="2.5" stroke-linecap="round"/><line x1="26" y1="14" x2="14" y2="26" stroke="#fff" stroke-width="2.5" stroke-linecap="round"/></svg></div><div class="transfer-card-body"><div class="transfer-card-amount">¥${absVal}</div><div class="transfer-card-desc">钱包扣除${targetName ? '（' + targetName + '）' : ''}</div></div><div class="transfer-card-footer">扣除</div></div>`;
    } else {
      const descText = targetName ? `转账给${targetName}` : '发起了一笔转账';
      return `<div class="transfer-card"><div class="transfer-card-icon-wrap"><svg viewBox="0 0 40 40" width="28" height="28"><circle cx="20" cy="20" r="18" fill="none" stroke="#fff" stroke-width="2.5"/><path d="M12 17h12M24 17l-3-3" stroke="#fff" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" fill="none"/><path d="M28 23H16M16 23l3 3" stroke="#fff" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" fill="none"/></svg></div><div class="transfer-card-body"><div class="transfer-card-amount">¥${absVal}</div><div class="transfer-card-desc">${descText}</div></div><div class="transfer-card-footer">转账</div></div>`;
    }
  });
}

/** 转义文本并渲染转账卡片（用户消息） */
function escWithTransfer(str) {
  if (!str) return '';
  return crRenderInnerMonologues(renderTransferCards(esc(str)));
}

/** 将文本中的 [[image:...]] 标记渲染为 <img>，[转账：N元] 渲染为卡片，其余部分转义 */
function escWithImages(str) {
  if (window.AionRps) str = window.AionRps.stripCommands(str);
  if (window.AionCellarBar) str = window.AionCellarBar.stripCommands(str);
  if (window.CompositionCards) str = window.CompositionCards.stripCommands(str);
  if (!str) return '';
  const imgRe = /\[\[image:(\S+?)\]\]/g;
  let result = '';
  let lastIdx = 0;
  let match;
  while ((match = imgRe.exec(str)) !== null) {
    const before = str.slice(lastIdx, match.index);
    if (before) result += esc(before);
    // Connor 端 /uploads/ 在聊天室对应 /cr-uploads/
    let imgUrl = match[1];
    if (imgUrl.startsWith('/uploads/')) imgUrl = '/cr-uploads/' + imgUrl.slice('/uploads/'.length);
    result += `<img class="cr-inline-img" ${ChatImagePreview.attributes(imgUrl)} ${imageInteractionAttrs()}>`;
    lastIdx = imgRe.lastIndex;
  }
  const tail = str.slice(lastIdx);
  if (tail) result += esc(tail);
  return crRenderInnerMonologues(renderTransferCards(result));
}

// ══════════════════════════════════════════════════
//  ＋ 展开菜单
// ══════════════════════════════════════════════════

function crTogglePlusMenu() {
  const m = document.getElementById('crPlusMenu');
  m.classList.toggle('show');
}
function crClosePlusMenu() {
  document.getElementById('crPlusMenu').classList.remove('show');
}
function crInsertFutureLetterPrompt() {
  const input = document.getElementById('input');
  const promptText = window.SystemNoticeUI?.FUTURE_LETTER_CHAT_PROMPT || '';
  if (!input || !promptText) return;
  const existing = String(input.value || '').trim();
  input.value = existing ? `${existing}\n${promptText}` : promptText;
  input.dispatchEvent(new Event('input', { bubbles: true }));
  input.focus();
}
document.addEventListener('click', e => {
  const wrap = document.querySelector('.plus-menu-wrap');
  const menu = document.getElementById('crPlusMenu');
  if (menu && (wrap?.contains(e.target) || menu.contains(e.target))) return;
  crClosePlusMenu();
});

// ══════════════════════════════════════════════════
//  Android 原生桥接（iframe 穿透）
// ══════════════════════════════════════════════════
// 聊天室可能在 iframe 中加载，原生桥注入在顶层 WebView，需要穿透访问
function _getNativeBridge(name) {
  try { if (window[name]) return window[name]; } catch(e) {}
  try { if (window.parent && window.parent[name]) return window.parent[name]; } catch(e) {}
  try { if (window.top && window.top[name]) return window.top[name]; } catch(e) {}
  return null;
}

// ══════════════════════════════════════════════════
//  拍照功能
// ══════════════════════════════════════════════════

let _crCamOverlay = null;
let _crCamStream = null;
let _crCamUseNative = false;
let _crCamNativeTimer = null;
let _crCamFacing = 'environment';

function crOpenCamera() {
  if (_crCamOverlay) _crCamOverlay.remove();
  _crCamFacing = 'environment';
  _crCamOverlay = document.createElement('div');
  _crCamOverlay.className = 'camera-overlay show';
  _crCamOverlay.innerHTML = `
    <div class="camera-preview">
      <video id="crCamVideo" autoplay playsinline muted></video>
      <img id="crCamImg" style="display:none">
    </div>
    <div class="camera-bar">
      <button class="cam-close-btn" onclick="crCloseCamera()">✕</button>
      <button class="cam-shutter-btn" onclick="crCapturePhoto()">📷</button>
      <button class="cam-flip-btn" onclick="crFlipCam()">🔄</button>
    </div>
  `;
  document.body.appendChild(_crCamOverlay);
  _crStartCam();
}

async function _crStartCam() {
  try {
    _crCamStream = await navigator.mediaDevices.getUserMedia({
      video: { facingMode: _crCamFacing, width: { ideal: 1280 }, height: { ideal: 960 } },
      audio: false
    });
    const vid = document.getElementById('crCamVideo');
    if (vid) { vid.srcObject = _crCamStream; vid.style.transform = _crCamFacing === 'user' ? 'scaleX(-1)' : 'none'; vid.style.display = 'block'; vid.play().catch(()=>{}); }
    const img = document.getElementById('crCamImg');
    if (img) img.style.display = 'none';
    _crCamUseNative = false;
    return;
  } catch (e) { console.warn('[CR-Camera] getUserMedia failed:', e); }
  const _cam = _getNativeBridge('AionCamera');
  if (_cam) {
    const facing = _crCamFacing === 'user' ? 'user' : 'environment';
    const ok = typeof _cam.startPhoto === 'function' ? _cam.startPhoto(facing) : _cam.start(facing);
    if (ok) {
      _crCamUseNative = true;
      const vid = document.getElementById('crCamVideo');
      const img = document.getElementById('crCamImg');
      if (vid) vid.style.display = 'none';
      if (img) { img.style.display = 'block'; img.style.transform = _crCamFacing === 'user' ? 'scaleX(-1)' : 'none'; }
      _crPollCamFrame();
      return;
    }
  }
  (typeof aionAlert === 'function' ? aionAlert : alert)('无法打开摄像头');
  crCloseCamera();
}

function _crPollCamFrame() {
  const _cam = _getNativeBridge('AionCamera');
  if (!_crCamUseNative || !_cam) return;
  const frame = _cam.getFrame();
  if (frame) { const img = document.getElementById('crCamImg'); if (img) img.src = 'data:image/jpeg;base64,' + frame; }
  _crCamNativeTimer = requestAnimationFrame(_crPollCamFrame);
}

function _crStopCam() {
  if (_crCamNativeTimer) { cancelAnimationFrame(_crCamNativeTimer); _crCamNativeTimer = null; }
  if (_crCamUseNative) { const _cam = _getNativeBridge('AionCamera'); if (_cam) _cam.stop(); _crCamUseNative = false; }
  if (_crCamStream) { _crCamStream.getTracks().forEach(t => t.stop()); _crCamStream = null; }
}

function crCloseCamera() {
  _crStopCam();
  if (_crCamOverlay) { _crCamOverlay.remove(); _crCamOverlay = null; }
}

async function crFlipCam() {
  _crCamFacing = _crCamFacing === 'environment' ? 'user' : 'environment';
  if (_crCamUseNative) {
    const _cam = _getNativeBridge('AionCamera');
    if (_cam) _cam.flip();
    const img = document.getElementById('crCamImg');
    if (img) img.style.transform = _crCamFacing === 'user' ? 'scaleX(-1)' : 'none';
  } else {
    _crStopCam();
    await _crStartCam();
  }
}

async function crCapturePhoto() {
  let dataUrl = null;
  if (_crCamUseNative) {
    const _cam = _getNativeBridge('AionCamera');
    if (_cam) { const b64 = _cam.capture(); if (b64) dataUrl = 'data:image/jpeg;base64,' + b64; }
  } else if (_crCamStream) {
    const videoEl = document.getElementById('crCamVideo');
    if (videoEl) {
      const canvas = document.createElement('canvas');
      canvas.width = videoEl.videoWidth || 640;
      canvas.height = videoEl.videoHeight || 480;
      canvas.getContext('2d').drawImage(videoEl, 0, 0, canvas.width, canvas.height);
      dataUrl = canvas.toDataURL('image/jpeg', 0.9);
    }
  }
  if (!dataUrl) { (typeof aionAlert === 'function' ? aionAlert : alert)('拍照失败'); return; }
  crCloseCamera();
  const resp = await fetch(dataUrl);
  const blob = await resp.blob();
  const photo = new File([blob], 'photo_' + Date.now() + '.jpg', { type: blob.type });
  try {
    await ChatImageUpload.add(`${API}/upload`, photo, pendingAttachments, renderPreview, !!currentRoom?.steward);
  } catch (err) { toast(err.message); }
}

// ══════════════════════════════════════════════════
//  语音消息
// ══════════════════════════════════════════════════

let _crVoiceMode = false;
let _crVoiceRecording = false;
let _crVoiceMediaRecorder = null;
let _crVoiceStream = null;
let _crVoiceChunks = [];
let _crVoiceStartTime = 0;
let _crVoiceTimerInterval = null;
let _crVoiceOverlay = null;
let _crVoiceCancelled = false;
let _crVoiceNativeChunks = [];
let _crVoiceUseNative = false;
let _crVoiceLocalSession = null;
let _crVoiceFinishing = false;
let _crVoiceTarget = null;
let _crVoiceResumeAmbient = false;
let _crVoiceResumeTimer = null;

// 语音消息播放
let _crVoiceAudio = null;
function crPlayVoice(el, url) {
  if (_crVoiceAudio && el.classList.contains('playing')) {
    _crVoiceAudio.pause(); _crVoiceAudio = null;
    el.classList.remove('playing'); el.querySelector('.vb-play').textContent = '▶';
    return;
  }
  document.querySelectorAll('.voice-bubble.playing').forEach(b => {
    b.classList.remove('playing'); b.querySelector('.vb-play').textContent = '▶';
  });
  if (_crVoiceAudio) { _crVoiceAudio.pause(); _crVoiceAudio = null; }
  const audio = window.createAionVoiceMessageAudio?.(url) || new Audio(url);
  _crVoiceAudio = audio;
  el.classList.add('playing');
  el.querySelector('.vb-play').textContent = '⏸';
  const reset = () => {
    if (_crVoiceAudio !== audio) return;
    el.classList.remove('playing');
    el.querySelector('.vb-play').textContent = '▶';
    _crVoiceAudio = null;
  };
  audio.onended = reset;
  const failed = () => {
    reset();
    if (window.AionOfflineChat?.isOffline?.()) toast('这条语音没有缓存在手机上');
  };
  audio.onerror = failed;
  audio.play().catch(failed);
}

function crToggleVoiceMode() {
  _crVoiceMode = !_crVoiceMode;
  const composerEl = document.getElementById('composer');
  const voiceRow = document.getElementById('crVoiceModeRow');
  if (_crVoiceMode) {
    composerEl.style.display = 'none';
    voiceRow.classList.add('active');
    _crInitVoiceHoldBtn();
  } else {
    if (currentRoom) composerEl.style.display = 'flex';
    voiceRow.classList.remove('active');
  }
}

function _crInitVoiceHoldBtn() {
  const btn = document.getElementById('crVoiceHoldBtn');
  if (btn._inited) return;
  btn._inited = true;
  btn.addEventListener('mousedown', e => { e.preventDefault(); _crVoiceStartRecord(e); });
  document.addEventListener('mousemove', e => { if (_crVoiceRecording) _crVoiceTrackPointer(e); });
  document.addEventListener('mouseup', e => { if (_crVoiceRecording) _crVoiceStopRecord(e); });
  btn.addEventListener('touchstart', e => { e.preventDefault(); _crVoiceStartRecord(e.touches[0]); }, {passive:false});
  document.addEventListener('touchmove', e => { if (_crVoiceRecording) _crVoiceTrackPointer(e.touches[0]); }, {passive:false});
  document.addEventListener('touchend', e => { if (_crVoiceRecording) _crVoiceStopRecord(e.changedTouches[0]); });
  document.addEventListener('touchcancel', e => { if (_crVoiceRecording) { _crVoiceCancelled = true; _crVoiceStopRecord(e.changedTouches?.[0]); } });
}

function crStopPlaybackForVoiceRecord() {
  crStopTTS();
  if (typeof crReplayAudio !== 'undefined' && crReplayAudio) {
    try { crReplayAudio.pause(); } catch (_) {}
    try { crReplayAudio.endSpeech?.(); } catch (_) {}
    try { crReplayAudio.src = ''; } catch (_) {}
  }
  if (typeof crReplayChunks !== 'undefined') crReplayChunks = [];
  if (typeof crReplayToken !== 'undefined') crReplayToken++;
  if (typeof crReplayDiscoverPromise !== 'undefined') crReplayDiscoverPromise = null;
  document.querySelectorAll('.tts-replay-btn.playing, .tts-replay-btn.synthesizing').forEach(b => {
    b.classList.remove('playing', 'synthesizing');
    b.title = '重听语音';
  });
  if (_crVoiceAudio) {
    try { _crVoiceAudio.pause(); } catch (_) {}
    _crVoiceAudio = null;
  }
  document.querySelectorAll('.voice-bubble.playing').forEach(b => {
    b.classList.remove('playing');
    const playEl = b.querySelector('.vb-play');
    if (playEl) playEl.textContent = '▶';
  });
}

async function _crVoiceStartRecord(evt) {
  if (!crRequireModels()) return;
  if (_crVoiceRecording || _crVoiceFinishing || isSending) return;
  crStopPlaybackForVoiceRecord();
  if (_crVoiceResumeTimer) { clearTimeout(_crVoiceResumeTimer); _crVoiceResumeTimer = null; }
  if (crAmbientCanRun()) {
    _crVoiceResumeAmbient = true;
    crAmbientStop(false);
  }
  _crVoiceRecording = true;
  _crVoiceCancelled = false;
  _crVoiceChunks = [];
  _crVoiceNativeChunks = [];
  _crVoiceStartTime = Date.now();
  _crVoiceTarget = currentRoom?.id;

  _crVoiceOverlay = document.createElement('div');
  _crVoiceOverlay.className = 'voice-record-overlay active';
  _crVoiceOverlay.innerHTML = `
    <div class="vr-bg"></div>
    <div class="vr-trash-zone" id="crVrTrash">🗑️</div>
    <div class="vr-transcript" id="crVrTranscript" hidden></div>
    <div class="vr-timer" id="crVrTimer">0:00</div>
    <div class="vr-hint" id="crVrHint">↑ 上滑取消</div>
  `;
  document.body.appendChild(_crVoiceOverlay);

  _crVoiceTimerInterval = setInterval(() => {
    if (_crVoiceTarget !== (currentRoom?.id)) { _crVoiceCleanup(); return; }
    const sec = Math.floor((Date.now() - _crVoiceStartTime) / 1000);
    const m = Math.floor(sec / 60), s = sec % 60;
    const timer = document.getElementById('crVrTimer');
    if (timer) timer.textContent = `${m}:${String(s).padStart(2, '0')}`;
  }, 200);

  const btn = document.getElementById('crVoiceHoldBtn');
  btn.classList.add('recording'); btn.textContent = '松开 发送';

  _crVoiceUseNative = false;

  if (window.AionLocalVoice?.enabled()) {
    const subtitle = document.getElementById('crVrTranscript');
    subtitle.hidden = false;
    subtitle.textContent = '正在准备本地识别…';
    try {
      _crVoiceLocalSession = window.AionLocalVoice.start({
        onText: text => { subtitle.textContent = text || '正在听…'; subtitle.scrollTop = subtitle.scrollHeight; },
        onReady: () => { if (!subtitle.textContent || subtitle.textContent === '正在准备本地识别…') subtitle.textContent = '正在听…'; },
        onError: message => { _crVoiceCleanup(); toast(message); },
        onCancel: () => _crVoiceCleanup()
      });
    } catch (e) { _crVoiceCleanup(); toast(e.message || '本地识别启动失败'); }
    return;
  }


  // Android WebView：直接用原生录音桥（绕过 HTTPS 限制）
  // 注意：聊天室可能在 iframe 中加载，AionAudio 注入在顶层 WebView
  const _AionAudio = _getNativeBridge('AionAudio');
  if (_AionAudio) {
    _crVoiceUseNative = true; _crVoiceNativeChunks = [];
    window._voiceNativeOnChunk = (b64) => { _crVoiceNativeChunks.push(b64); };
    // 同时在顶层窗口注册回调（AudioBridge 的 evaluateJavascript 在顶层执行）
    try { if (window.top !== window) window.top._voiceNativeOnChunk = window._voiceNativeOnChunk; } catch(e) {}
    try { if (window.parent !== window) window.parent._voiceNativeOnChunk = window._voiceNativeOnChunk; } catch(e) {}
    const ok = _AionAudio.start();
    if (!ok) { toast('麦克风启动失败'); _crVoiceCleanup(); return; }
    return;
  }

  // 浏览器：使用 getUserMedia + MediaRecorder
  try {
    _crVoiceStream = await navigator.mediaDevices.getUserMedia({ audio: true });
    const mime = _crGetVoiceMime();
    _crVoiceMediaRecorder = new MediaRecorder(_crVoiceStream, mime ? { mimeType: mime } : undefined);
    _crVoiceMediaRecorder.ondataavailable = e => { if (e.data.size > 0) _crVoiceChunks.push(e.data); };
    _crVoiceMediaRecorder.start();
  } catch (e) {
    console.warn('[CR-Voice] getUserMedia failed:', e);
    (typeof aionAlert === 'function' ? aionAlert : alert)('无法访问麦克风');
    _crVoiceCleanup();
  }
}

function _crGetVoiceMime() {
  if (typeof MediaRecorder !== 'undefined') {
    if (MediaRecorder.isTypeSupported('audio/webm;codecs=opus')) return 'audio/webm;codecs=opus';
    if (MediaRecorder.isTypeSupported('audio/webm')) return 'audio/webm';
    if (MediaRecorder.isTypeSupported('audio/mp4')) return 'audio/mp4';
  }
  return '';
}

function _crVoiceTrackPointer(evt) {
  const trash = document.getElementById('crVrTrash');
  const hint = document.getElementById('crVrHint');
  if (!trash) return;
  const r = trash.getBoundingClientRect();
  const dist = Math.sqrt((evt.clientX - r.left - r.width/2)**2 + (evt.clientY - r.top - r.height/2)**2);
  if (dist < 60) {
    trash.classList.add('hover'); if (hint) hint.textContent = '松开 取消'; _crVoiceCancelled = true;
  } else {
    trash.classList.remove('hover'); if (hint) hint.textContent = '↑ 上滑取消'; _crVoiceCancelled = false;
  }
}

async function _crVoiceStopRecord(evt) {
  if (!_crVoiceRecording) return;
  _crVoiceRecording = false;
  const duration = (Date.now() - _crVoiceStartTime) / 1000;

  if (evt) {
    const trash = document.getElementById('crVrTrash');
    if (trash) {
      const r = trash.getBoundingClientRect();
      const dist = Math.sqrt((evt.clientX - r.left - r.width/2)**2 + (evt.clientY - r.top - r.height/2)**2);
      if (dist < 60) _crVoiceCancelled = true;
    }
  }

  if (_crVoiceCancelled || duration < 0.5) { _crVoiceCleanup(); return; }

  if (_crVoiceLocalSession) {
    const session = _crVoiceLocalSession;
    const targetId = _crVoiceTarget;
    _crVoiceFinishing = true;
    if (_crVoiceTimerInterval) { clearInterval(_crVoiceTimerInterval); _crVoiceTimerInterval = null; }
    const hint = document.getElementById('crVrHint');
    if (hint) hint.textContent = '正在完成识别…';
    try {
      const result = await session.finish();
      _crVoiceCleanup();
      if (!result || targetId !== (currentRoom?.id) || document.hidden || window.AionLocalVoice?.isVisible?.() === false) return;
      if (!result.text?.trim()) { toast('没有听清，请再说一次'); return; }
      if (result.duration < 0.5) return;
      await _crVoiceSend(window.AionLocalVoice.wavBlob(result.wav), result.duration, result.text.trim(), targetId);
    } finally { _crVoiceFinishing = false; _crResumeAmbientAfterVoice(); }
    return;
  }

  let audioBlob;
  if (_crVoiceUseNative) {
    const _aa = _getNativeBridge('AionAudio');
    if (_aa) try { _aa.stop(); } catch(e) {}
    audioBlob = _crBuildWav(_crVoiceNativeChunks);
  } else {
    if (_crVoiceMediaRecorder && _crVoiceMediaRecorder.state !== 'inactive') {
      audioBlob = await new Promise(resolve => {
        _crVoiceMediaRecorder.onstop = () => { resolve(new Blob(_crVoiceChunks, { type: _crVoiceMediaRecorder.mimeType || 'audio/webm' })); };
        _crVoiceMediaRecorder.stop();
      });
    }
  }

  _crVoiceCleanup();
  if (!audioBlob || audioBlob.size < 100) { toast('录音数据为空，请重试'); return; }
  await _crVoiceSend(audioBlob, duration);
}

function _crVoiceCleanup() {
  if (_crVoiceLocalSession) { _crVoiceLocalSession.cancel(); _crVoiceLocalSession = null; }
  if (_crVoiceTimerInterval) { clearInterval(_crVoiceTimerInterval); _crVoiceTimerInterval = null; }
  if (_crVoiceOverlay) { _crVoiceOverlay.remove(); _crVoiceOverlay = null; }
  if (_crVoiceStream) { _crVoiceStream.getTracks().forEach(t => t.stop()); _crVoiceStream = null; }
  if (_crVoiceMediaRecorder) { try { _crVoiceMediaRecorder.stop(); } catch {} _crVoiceMediaRecorder = null; }
  if (_crVoiceUseNative) { const _aa = _getNativeBridge('AionAudio'); if (_aa) try { _aa.stop(); } catch {} }
  _crVoiceRecording = false; _crVoiceChunks = []; _crVoiceNativeChunks = [];
  const btn = document.getElementById('crVoiceHoldBtn');
  if (btn) { btn.classList.remove('recording'); btn.textContent = '按住 说话'; }
  _crResumeAmbientAfterVoice();
}

function _crResumeAmbientAfterVoice() {
  if (_crVoiceResumeTimer) clearTimeout(_crVoiceResumeTimer);
  if (!_crVoiceResumeAmbient) return;
  _crVoiceResumeTimer = setTimeout(() => {
    _crVoiceResumeTimer = null;
    if (_crVoiceRecording || _crVoiceFinishing) return;
    _crVoiceResumeAmbient = false;
    crAmbientSyncRunning().catch(() => {});
  }, 350);
}

function _crBuildWav(chunks) {
  let totalLen = 0;
  const bufs = chunks.map(b64 => {
    const bin = atob(b64); const buf = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) buf[i] = bin.charCodeAt(i);
    totalLen += buf.length; return buf;
  });
  const sampleRate = 16000, numCh = 1, bps = 16;
  const header = new ArrayBuffer(44), v = new DataView(header);
  const ws = (o, s) => { for (let i = 0; i < s.length; i++) v.setUint8(o+i, s.charCodeAt(i)); };
  ws(0,'RIFF'); v.setUint32(4, 36+totalLen, true); ws(8,'WAVE'); ws(12,'fmt ');
  v.setUint32(16,16,true); v.setUint16(20,1,true); v.setUint16(22,numCh,true);
  v.setUint32(24,sampleRate,true); v.setUint32(28,sampleRate*numCh*bps/8,true);
  v.setUint16(32,numCh*bps/8,true); v.setUint16(34,bps,true); ws(36,'data'); v.setUint32(40,totalLen,true);
  const wav = new Uint8Array(44+totalLen); wav.set(new Uint8Array(header), 0);
  let off = 44; for (const buf of bufs) { wav.set(buf, off); off += buf.length; }
  return new Blob([wav], { type: 'audio/wav' });
}

async function _crVoiceSend(audioBlob, duration, localTranscript = null, targetId = currentRoom?.id) {
  if (!crRecordOnly() && !crRequireModels()) return;
  if (!currentRoom || isSending) return;

  // 1. 上传音频
  const ext = audioBlob.type.includes('wav') ? 'wav' : (audioBlob.type.includes('mp4') ? 'mp4' : 'webm');
  const fd = new FormData();
  fd.append('file', audioBlob, `voice_${Date.now()}.${ext}`);
  let uploadRes;
  try {
    const res = await fetch(`${API}/upload`, { method: 'POST', body: fd });
    uploadRes = await res.json();
    if (uploadRes.error) { toast(uploadRes.error); return; }
  } catch (e) { toast('语音上传失败'); return; }

  // 2. 转写
  const fd2 = new FormData();
  fd2.append('file', audioBlob, `voice.${ext}`);
  let transcript = localTranscript == null ? '' : localTranscript;
  for (let _try = 0; localTranscript == null && _try < 2; _try++) {
    try {
      const body = _try === 0 ? fd2 : (() => { const f = new FormData(); f.append('file', audioBlob, `voice.${ext}`); return f; })();
      const res = await fetch('/api/voice/transcribe', { method: 'POST', body });
      const r = await res.json();
      transcript = r.text || '';
      if (transcript) break;
    } catch (e) { console.warn(`[CR-Voice] Transcribe attempt ${_try+1} failed:`, e); }
  }

  if (targetId !== (currentRoom?.id) || isSending || document.hidden || window.AionLocalVoice?.isVisible?.() === false) return;

  // 3. 构建语音附件并发送
  const voiceAtt = { type: 'voice', url: uploadRes.url, duration: Math.round(duration * 10) / 10, transcript };

  const generation = _crControl.begin(currentRoom.id);
  isSending = true;
  crShowGenerationStop();

  const attachments = [voiceAtt.url];
  const recordOnly = crRecordOnly();
  const voiceAttachmentsFull = [voiceAtt];
  playSend();
  const localRow = appendMessage({ sender: 'user', content: '', created_at: Date.now()/1000, attachments: voiceAttachmentsFull });
  if (localRow) localRow.dataset.localEcho = '1';

  try {
    const resp = await _crControl.fetch(generation, `${API}/rooms/${currentRoom.id}/send`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        content: transcript || '',
        rps_round_id: window.AionRps?.pendingRoundId() || '',
        model: chatroomModel,
        connor_model: chatroomConnorModel,
        attachments,
        voice_attachments: voiceAttachmentsFull,
        record_only: recordOnly,
        tts_enabled: crTtsEnabled,
        tts_aion_voice: crTtsAionVoice,
        tts_connor_voice: crTtsConnorVoice
      }),
    });

    await consumeChatroomSSE(resp);
    if (recordOnly && resp.ok && _crControl.isCurrent(generation)) toast('已保存');
  } catch (err) {
    if (generation.stopped || err.name === 'AbortError') return; toast('发送失败: ' + err.message); }
  finally {
    if (_crControl.isCurrent(generation)) {
      isSending = false;
      crShowGenerationSend();
      endStreamingBubble();
      crRefocusComposerAfterSend();
      _crControl.finish(generation);
    }
  }
}

// ══════════════════════════════════════════════════
//  密语时刻（BLE 玩具控制）
// ══════════════════════════════════════════════════

const CR_TOY_SERVICE_UUID = 0xEE01, CR_TOY_WRITE_UUID = 0xEE03, CR_TOY_NOTIFY_UUID = 0xEE02;
let crToyDevice = null, crToyServer = null, crToyWriteChar = null, crToyConnected = false;
let crToyActivePreset = -1;
let crToyPresets = [];

// BLE 状态跨页面同步（BroadcastChannel）
const crBleCh = (typeof BroadcastChannel !== 'undefined') ? new BroadcastChannel('toy_ble_state') : null;
function crBleNotify(connected) { if (crBleCh) crBleCh.postMessage({ connected }); }
if (crBleCh) crBleCh.onmessage = function(ev) {
  crToyConnected = !!ev.data.connected;
  crToyUpdateUI();
  if (crToyConnected) crToyLog('已连接（来自其他页面）', 'wl-sys');
  else crToyLog('已断开（来自其他页面）', 'wl-err');
};

// 原生 BLE 回调（Android APK）
window.toyNativeBle = window.toyNativeBle || {};
const _origOnConn = window.toyNativeBle.onConnected;
const _origOnDisc = window.toyNativeBle.onDisconnected;
window.toyNativeBle.onConnected = function() { crToyConnected = true; crToyUpdateUI(); crToyLog('已连接 ♡', 'wl-sys'); crBleNotify(true); if (_origOnConn) _origOnConn(); };
window.toyNativeBle.onDisconnected = function() { crToyConnected = false; crToyUpdateUI(); crToyLog('断开', 'wl-err'); crBleNotify(false); if (_origOnDisc) _origOnDisc(); };

const CR_TOY_MOTORS = [
  { label:'震动', gearsSpec:'0001', modeSpec:'0002',
    modes:[{id:1,name:'全身酥麻'},{id:2,name:'渐入佳境'},{id:3,name:'循序渐进'},{id:4,name:'欢呼雀跃'}] },
  { label:'电流', gearsSpec:'0003', modeSpec:'0004',
    modes:[{id:1,name:'温柔涟漪'},{id:2,name:'娇舌搅动'},{id:3,name:'风驰快感'},{id:4,name:'浪潮不断'}] },
  { label:'吮吸', gearsSpec:'0007', modeSpec:'0008',
    modes:[{id:1,name:'连绵不绝'},{id:2,name:'深海暗涌'},{id:3,name:'爆裂冲刺'},{id:4,name:'浪潮不断'}] },
];
const CR_TOY_PNAMES = ['微风轻拂','春水初生','暗流涌动','如梦似幻','情潮渐涨','烈焰焚身','极乐之巅','魂飞魄散','失控'];
const CR_TOY_PICONS = ['🌸','💧','🌊','✨','🔥','💥','⚡','💀','🌀'];
const CR_TOY_DEF_PRESETS = [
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

function crToyLoadPresets() {
  try { const s = localStorage.getItem('sosexy_presets_v3'); if (s) { crToyPresets = JSON.parse(s); return; } } catch(e) {}
  crToyPresets = JSON.parse(JSON.stringify(CR_TOY_DEF_PRESETS));
}
function crToySavePresets() { localStorage.setItem('sosexy_presets_v3', JSON.stringify(crToyPresets)); }

function crToyLog(msg, cls='') {
  const a = document.getElementById('crToyLogArea'); if (!a) return;
  const d = document.createElement('div'); d.className = cls;
  d.textContent = `[${new Date().toLocaleTimeString('zh-CN',{hour12:false})}] ${msg}`;
  a.appendChild(d); a.scrollTop = a.scrollHeight;
}

function crToyHexToBytes(h) { const b=[]; for(let i=0;i<h.length;i+=2) b.push(parseInt(h.substr(i,2),16)); return b; }
function crToyToHex2(n) { return n.toString(16).padStart(2,'0'); }
function crToyBuildDualCmd(s1,v1,s2,v2) { return '02'+s1+'11'+crToyToHex2(v1)+s2+'11'+crToyToHex2(v2); }
function crToyBuildStopCmd() { return '03000111000003110000071100'; }
function crToySleep(ms) { return new Promise(r => setTimeout(r, ms)); }

async function crToySendData2(hexCmd) {
  if (window.AionBle && window.AionBle.isConnected()) {
    crToyLog('→ ' + hexCmd, 'wl-send');
    window.AionBle.sendData(hexCmd);
    return;
  }
  if (!crToyWriteChar) { crToyLog('未连接','wl-err'); return; }
  const full = '00' + hexCmd;
  crToyLog('→ ' + hexCmd, 'wl-send');
  const data = crToyHexToBytes(full), chunks = [];
  for (let i = 0; i < data.length; i += 18) chunks.push(data.slice(i, i+18));
  const rnd = Math.floor(Math.random() * 255), pkts = [];
  for (let i = 0; i < chunks.length; i++) pkts.push([rnd, i+1, ...chunks[i]]);
  if (chunks.length > 0 && chunks[chunks.length-1].length === 18) pkts.push([rnd, chunks.length+1]);
  for (let i = 0; i < pkts.length; i++) {
    const p = new Uint8Array(pkts[i]);
    try {
      if (crToyWriteChar.properties.write) await crToyWriteChar.writeValueWithResponse(p);
      else await crToyWriteChar.writeValueWithoutResponse(p);
    } catch(e) { crToyLog('写入失败:'+e.message,'wl-err'); return; }
    if (pkts.length > 1 && i < pkts.length-1) await crToySleep(30);
  }
}

async function crToyApplyPreset(p) {
  for (let i = 0; i < 3; i++) {
    const m = p.motors[i], mo = CR_TOY_MOTORS[i];
    await crToySendData2(crToyBuildDualCmd(mo.modeSpec, m.mode||1, mo.gearsSpec, m.on ? m.speed : 0));
    await crToySleep(80);
  }
}

async function crToyActivatePreset(idx) {
  crToyActivePreset = idx; crToyRenderGrid();
  const p = crToyPresets[idx];
  crToyLog('⚡ ' + CR_TOY_PNAMES[idx], 'wl-sys');
  await crToyApplyPreset(p);
}

function crToyStopAll() {
  crToyActivePreset = -1;
  crToySendData2(crToyBuildStopCmd());
  crToyLog('⏹ 停止', 'wl-sys');
  crToyRenderGrid();
}

// AI 指令处理器（供 WS/SSE toy_command 事件调用）
function toyExecCmd(cmd) {
  cmd = cmd.trim().toUpperCase();
  if (cmd === 'STOP' || cmd === '0') { crToyStopAll(); return; }
  const n = parseInt(cmd);
  if (n >= 1 && n <= 9) { crToyActivatePreset(n - 1); return; }
  crToyLog('无效指令:' + cmd, 'wl-err');
}

function crToyRenderGrid() {
  const g = document.getElementById('crToyPresetGrid'); if (!g) return;
  g.innerHTML = '';
  for (let i = 0; i < 9; i++) {
    const d = document.createElement('div');
    d.className = 'whisper-p-btn' + (i === crToyActivePreset ? ' active' : '');
    d.innerHTML = `<span class="wp-icon">${CR_TOY_PICONS[i]}</span><span class="wp-name">${CR_TOY_PNAMES[i]}</span><button class="wp-edit" onclick="event.stopPropagation();crToyOpenEditor(${i})">⚙</button>`;
    d.onclick = () => { if (crToyConnected || (window.AionBle && window.AionBle.isConnected())) crToyActivatePreset(i); else crToyLog('请先连接','wl-err'); };
    g.appendChild(d);
  }
}

function crToyUpdateUI() {
  const dot = document.getElementById('crToyDot'), label = document.getElementById('crToyConnLabel'), btn = document.getElementById('crToyConnBtn');
  if (dot) dot.className = 'whisper-dot ' + (crToyConnected ? 'on' : 'off');
  if (label) label.textContent = crToyConnected ? (crToyDevice?.name || '已连接') : '未连接';
  if (btn) btn.textContent = crToyConnected ? '断开' : '连接';
}

async function crToyToggleConnect() {
  if (crToyConnected) { crToyDisconnect(); return; }
  if (window.AionBle) { window.AionBle.connect(); return; }
  if (!navigator.bluetooth) { crToyLog('此浏览器不支持 Web Bluetooth','wl-err'); return; }
  try {
    crToyLog('搜索中...', 'wl-sys');
    crToyDevice = await navigator.bluetooth.requestDevice({ filters: [{ namePrefix: 'SOSEXY' }], optionalServices: [CR_TOY_SERVICE_UUID] });
    crToyLog(crToyDevice.name || '已找到设备', 'wl-sys');
    crToyDevice.addEventListener('gattserverdisconnected', () => { crToyConnected = false; crToyWriteChar = null; crToyUpdateUI(); crToyLog('断开','wl-err'); });
    crToyServer = await crToyDevice.gatt.connect();
    const svc = await crToyServer.getPrimaryService(CR_TOY_SERVICE_UUID);
    crToyWriteChar = await svc.getCharacteristic(CR_TOY_WRITE_UUID);
    try { const nc = await svc.getCharacteristic(CR_TOY_NOTIFY_UUID); await nc.startNotifications(); } catch(e) {}
    crToyConnected = true;
    crToyUpdateUI();
    crToyLog('已连接 ♡', 'wl-sys');
    crBleNotify(true);
  } catch(e) { crToyLog('连接失败:'+e.message, 'wl-err'); }
}

function crToyDisconnect() {
  crToyStopAll();
  if (window.AionBle) { window.AionBle.disconnect(); }
  else if (crToyDevice && crToyDevice.gatt.connected) { crToyDevice.gatt.disconnect(); }
  crToyConnected = false; crToyWriteChar = null;
  crToyUpdateUI(); crToyLog('已断开', 'wl-sys');
  crBleNotify(false);
}

function crOpenWhisper() {
  crToyLoadPresets();
  // 检查原生 BLE 桥接的实际连接状态（从 Aion 页面连接的也能用）
  if (window.AionBle && typeof window.AionBle.isConnected === 'function') {
    crToyConnected = window.AionBle.isConnected();
  }
  crToyRenderGrid();
  crToyUpdateUI();
  document.getElementById('crWhisperModeToggle').checked = crWhisperMode;
  document.getElementById('crWhisperModal').classList.add('show');
}
function crCloseWhisper() { document.getElementById('crWhisperModal').classList.remove('show'); }

// ══════════════════════════════════════════════════
//  Connor 钱包
// ══════════════════════════════════════════════════

let crTransferTarget = 'connor'; // 'connor' | 'aion'

function crTransferProblem(text) {
  // 钱包只为原两人开设：新居民单聊里手写的转账在发送前就提示，服务端同样会拒绝。
  if (crRoomAccess() === 'chat' && /\[转账(?:给[^：:]+?)?[：:]\s*-?\d+(?:\.\d+)?\s*元\]/.test(text)) {
    return '这位居民暂时不能收转账。';
  }
  const direct = currentRoom?.type === 'connor_1v1';
  const names = direct ? [crConnorName] : [crConnorName, crAiName];
  const label = name => name.trim().toLowerCase();
  for (const [, target] of text.matchAll(/\[转账(?:给([^：:]+?))?[：:]\s*-?\d+(?:\.\d+)?\s*元\]/g)) {
    if (!target && !direct) return '群聊转账需要指定收款人，请从转账窗口选择。';
    if (!target) continue;
    const count = names.filter(name => label(name) === label(target)).length;
    if (!count) return '收款人不在当前聊天的可选范围内，请重新选择。';
    if (count > 1 || label(target) === label(crUserName)) return '有成员同名，无法确认收款人，请先区分名字。';
  }
  return '';
}

function crOpenTransferDialog() {
  crTransferTarget = 'connor';
  document.getElementById('crTransferTargetAion').hidden = currentRoom?.type !== 'group';
  document.getElementById('crTransferTargetConnor').textContent = crConnorName;
  document.getElementById('crTransferTargetAion').textContent = crAiName;
  document.getElementById('crTransferTargetConnor').classList.add('active');
  document.getElementById('crTransferTargetAion').classList.remove('active');
  document.getElementById('crTransferDialogTitle').textContent = `给【${crConnorName}】转账`;
  document.getElementById('crTransferAmountInput').value = '';
  document.getElementById('crTransferDialogOverlay').classList.add('show');
  setTimeout(() => document.getElementById('crTransferAmountInput').focus(), 100);
}

function crSwitchTransferTarget(target) {
  if (target !== 'connor' && !(target === 'aion' && currentRoom?.type === 'group')) return;
  crTransferTarget = target;
  const name = target === 'aion' ? crAiName : crConnorName;
  document.getElementById('crTransferDialogTitle').textContent = `给【${name}】转账`;
  document.getElementById('crTransferTargetConnor').classList.toggle('active', target === 'connor');
  document.getElementById('crTransferTargetAion').classList.toggle('active', target === 'aion');
}

function crCloseTransferDialog() {
  document.getElementById('crTransferDialogOverlay').classList.remove('show');
}

function crConfirmTransfer() {
  const val = document.getElementById('crTransferAmountInput').value.trim();
  if (!val || isNaN(Number(val)) || Number(val) === 0) return;
  const n = Number(val);
  const targetName = crTransferTarget === 'aion' ? crAiName : crConnorName;
  const tag = `[转账给${targetName}：${n}元]`;
  const problem = crTransferProblem(tag);
  if (problem) { toast(problem); return; }
  const cur = inputEl.value;
  inputEl.value = cur ? cur + ' ' + tag : tag;
  resizeInput();
  crCloseTransferDialog();
  inputEl.focus();
}

async function crOpenWalletPanel() {
  document.getElementById('crWalletPanelOverlay').classList.add('show');
  closeSidebar();
  try {
    const [balRes, txRes] = await Promise.all([
      fetch('/api/connor-wallet/balance').then(r => r.json()),
      fetch('/api/connor-wallet/transactions?limit=50').then(r => r.json())
    ]);
    document.getElementById('crWalletBalanceValue').textContent = `¥${(balRes.balance || 0).toFixed(2)}`;
    const list = document.getElementById('crWalletTxList');
    if (!txRes || txRes.length === 0) {
      list.innerHTML = '<div class="wallet-tx-empty">暂无转账记录</div>';
    } else {
      list.innerHTML = txRes.map(tx => {
        const isAi = tx.record_type === 'connor_wallet_ai';
        const d = new Date(tx.created_at * 1000);
        const timeStr = `${d.getMonth()+1}/${d.getDate()} ${String(d.getHours()).padStart(2,'0')}:${String(d.getMinutes()).padStart(2,'0')}`;
        const sign = tx.amount >= 0 ? '+' : '';
        const cls = tx.amount >= 0 ? 'positive' : 'negative';
        const uName = '用户';
        let desc = tx.description || (isAi ? `${crConnorName}转账` : `${uName}转账`);
        return `<div class="wallet-tx-item"><div><div class="wallet-tx-desc">${esc(desc)}</div><div class="wallet-tx-time">${timeStr}</div></div><div class="wallet-tx-amount ${cls}">${sign}${tx.amount.toFixed(2)}</div></div>`;
      }).join('');
    }
  } catch(e) {
    document.getElementById('crWalletTxList').innerHTML = '<div class="wallet-tx-empty">加载失败</div>';
  }
}

function crCloseWalletPanel() {
  document.getElementById('crWalletPanelOverlay').classList.remove('show');
}

function crOnWhisperModeChange() {
  crWhisperMode = document.getElementById('crWhisperModeToggle').checked;
  crToyLog(crWhisperMode ? '🔮 密语模式已开启' : '🔮 密语模式已关闭', 'wl-sys');
}

// ── 预设编辑器 ──
function crToyOpenEditor(idx) {
  const p = crToyPresets[idx];
  let h = `<h3>${CR_TOY_PICONS[idx]} ${CR_TOY_PNAMES[idx]}</h3>`;
  for (let mi = 0; mi < 3; mi++) {
    const ms = p.motors[mi], mo = CR_TOY_MOTORS[mi];
    h += `<div class="toy-me-block"><div class="toy-me-head"><span>${mo.label}</span>
    <label class="toggle-switch" style="transform:scale(.8)"><input type="checkbox" id="crteo${mi}" ${ms.on?'checked':''}><span class="toggle-slider"></span></label>
    </div><div class="toy-chip-row" id="crtem${mi}">
    ${mo.modes.map(md => `<span class="toy-chip${md.id===ms.mode?' sel':''}" data-mid="${md.id}" onclick="crToyESel(${mi},${md.id})">${md.name}</span>`).join('')}
    </div><div class="toy-ed-speed"><label>速度</label>
    <input type="range" min="0" max="100" value="${ms.speed}" id="crtes${mi}" oninput="document.getElementById('crtev${mi}').textContent=this.value">
    <span class="toy-ed-sv" id="crtev${mi}">${ms.speed}</span></div></div>`;
  }
  h += `<div class="toy-sheet-btns"><button class="toy-sb-cancel" onclick="crToyCloseEditor()">取消</button><button class="toy-sb-save" onclick="crToySaveEd(${idx})">保存</button></div>`;
  document.getElementById('crToyEditContent').innerHTML = h;
  document.getElementById('crToyEditorOverlay').classList.add('show');
}

function crToyESel(mi, mid) {
  document.querySelectorAll(`#crtem${mi} .toy-chip`).forEach(c => c.classList.toggle('sel', parseInt(c.dataset.mid) === mid));
}

function crToySaveEd(idx) {
  const p = crToyPresets[idx];
  for (let mi = 0; mi < 3; mi++) {
    p.motors[mi].on = document.getElementById(`crteo${mi}`).checked ? 1 : 0;
    const sc = document.querySelector(`#crtem${mi} .toy-chip.sel`);
    if (sc) p.motors[mi].mode = parseInt(sc.dataset.mid);
    p.motors[mi].speed = parseInt(document.getElementById(`crtes${mi}`).value);
  }
  crToySavePresets(); crToyCloseEditor(); crToyRenderGrid();
  crToyLog(`预设${idx+1}已保存`, 'wl-sys');
}

function crToyCloseEditor() { document.getElementById('crToyEditorOverlay').classList.remove('show'); }

// ══════════════════════════════════════════════════
//  初始化
// ══════════════════════════════════════════════════

(async function init() {
  // Start independent Cloudflare requests together. Only the message request
  // must wait for the room list, reducing startup from many round trips to two.
  const configPromise = api('/config');
  const roomPromise = api('/rooms');
  // Auxiliary requests must not hold the room list, cached messages or WebSocket hostage.
  crAmbientRefreshListenerState().then(() => crAmbientSyncRunning()).catch(() => null);
  fetchCurrentModel(configPromise).catch(() => null).finally(() => { crStartupModelsReady = true; });
  crLoadProactiveCompanionshipStatus().catch(() => null);

  const namesReady = configPromise.then(cfg => {
    applyChatroomNames(cfg);
    crTtsEnabled = !!cfg.tts_enabled;
    crTtsAionVoice = cfg.tts_aion_voice || '';
    crTtsConnorVoice = cfg.tts_connor_voice || '';
    chatroomConnorModel = cfg.connor_model || 'Codex';
    chatroomReplyOrder = cfg.reply_order || 'random';
    crApplyAmbientVoiceConfig(cfg);
  }).catch(() => {});
  if (!window.AionOfflineChat?.supported?.()) await namesReady;
  try {
    rooms = await roomPromise;
    renderRoomList();
  } catch(e) {
    rooms = [];
    renderRoomList();
  }
  try { if (window.frameElement) window.parent?.AionSubPageNavigation?.ready?.(window.frameElement); } catch (_) {}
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

  if (typeof document !== 'undefined' && typeof window !== 'undefined' && window.WindowTocUI?.mount && !window.WindowTocUI.instance) {
    const stackEl = document.getElementById('chatroomSidebarStack');
    if (stackEl) {
      window.WindowTocUI.mount({
        scopeType: 'chatroom',
        stackEl,
        listPaneEl: document.getElementById('chatroomListPane'),
        tocPaneEl: document.getElementById('chatroomTocPane'),
        tocBodyEl: document.getElementById('chatroomTocBody'),
        listCountEl: document.getElementById('chatroomListCount'),
        tocCountEl: document.getElementById('chatroomTocCount'),
        getScopeId: () => currentRoom?.id || '',
        getContextLimit: () => Number(currentRoom?.context_limit || currentRoom?.context_minutes || 30) || 30,
        onJump: async (msgId, _chapter, originScopeId) => {
          if (!originScopeId || (currentRoom?.id || '') === originScopeId) {
            await jumpToChatSearchResult(msgId, originScopeId || '');
          }
        },
        closeMobileSidebar: () => {
          if (typeof sidebarMobile !== 'undefined' && sidebarMobile?.matches) closeSidebar();
        },
      });
      window.WindowTocUI.setListCount(rooms.length);
    }
  }

  // 记忆库「查看原文」带上的 ?room=&msg= 只用这一次，随即从地址栏去掉。
  const { room: targetRoomId, msg: targetMsgId } = consumeLaunchQueryParams(['room', 'msg']);
  const targetRoom = rooms.find(r => r.id === targetRoomId);
  const requestedLumi = new URL(location.href).searchParams.get('view') === 'lumi';
  crApplyRoomSurface(targetRoom?.type || (requestedLumi ? 'connor_1v1' : 'group'));
  const defaultRoom = rooms.find(r => r.type === activeTab);
  // 默认打开最后一次聊天的房间
  if (targetRoom) {
    await selectRoom(targetRoomId);
    if (targetMsgId) setTimeout(() => jumpToChatSearchResult(targetMsgId), 100);
  } else if (!currentRoom && defaultRoom) {
    await selectRoom(defaultRoom.id);
  } else if (window.AionOfflineChat?.isOffline?.()) {
    messagesEl.textContent = '这台手机还没有保存的聊天室消息。联网打开会话后，下次可在这里查看。';
  } else if (!currentRoom) {
    renderEmptyChat();
  }
  crAmbientSyncRunning();
  connectWS();
  resizeInput();

  window.consumeForwardedMemoryDraft = function() {
    try {
      const raw = localStorage.getItem('aion_memory_forward_draft');
      if (!raw) return false;
      const parsed = JSON.parse(raw);
      if (!parsed || parsed.target !== 'chatroom' || !parsed.text || (parsed.view && parsed.view !== activeTab)) return false;
      if (parsed.created_at && Date.now() - Number(parsed.created_at) > 600000) {
        localStorage.removeItem('aion_memory_forward_draft');
        return false;
      }
      const inputEl = document.getElementById('input');
      if (!inputEl) return false;
      localStorage.removeItem('aion_memory_forward_draft');
      inputEl.value = inputEl.value.trim() ? `${inputEl.value.replace(/\s+$/, '')}\n\n${parsed.text}` : String(parsed.text);
      if (typeof resizeInput === 'function') resizeInput();
      inputEl.focus();
      inputEl.setSelectionRange?.(inputEl.value.length, inputEl.value.length);
      return true;
    } catch (e) {
      return false;
    }
  };
  const _prevSubPageVis = window.onAionSubPageVisibilityChanged;
  window.onAionSubPageVisibilityChanged = function(visible) {
    if (typeof _prevSubPageVis === 'function') _prevSubPageVis(visible);
    if (visible) window.consumeForwardedMemoryDraft?.();
  };
  window.addEventListener('focus', () => window.consumeForwardedMemoryDraft?.());
  window.consumeForwardedMemoryDraft();
})();

let expressiveReplaySequence = 0;
window.ExpressiveVoice?.configure((url, text) => {
  const id = "cm_ev_" + Date.now() + "_" + (++expressiveReplaySequence);
  const now = Date.now() / 1000;
  crEnqueueTTSChunk(id, 0, url, now, crAmbientClientId, text, true);
  crFinishTTSForMsg(id, now, crAmbientClientId);
}, { audio: _ttsEngine.audio, isPlaying: () => _ttsEngine.playing, stop: crStopTTS, scope: 'chatroom' });

function crCloseTopAionModalDialog() {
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

window.handleAionBack = function handleChatroomBack() {
  if (window.AionImageViewer?.close?.()) return true;
  if (document.querySelector('.image-save-menu-overlay')) { closeImageSaveMenu(); return true; }
  if (crCloseTopAionModalDialog()) return true;
  if (typeof _crCamOverlay !== 'undefined' && _crCamOverlay) { crCloseCamera(); return true; }
  if (document.getElementById('crGeneratedSongPlayerOverlay')) { crCloseGeneratedSongPlayer(); return true; }
  const emberPopover = document.querySelector('.ember-header-popover:not([hidden])');
  if (emberPopover) {
    emberPopover.hidden = true;
    document.querySelector('.ember-header-more-btn')?.setAttribute('aria-expanded', 'false');
    return true;
  }
  if (document.querySelector('.msg-menu-dropdown.show')) { closeMsgMenus(); return true; }
  if (typeof crMsgFeedbackPopover !== 'undefined' && crMsgFeedbackPopover) { closeCrMsgFeedbackPopover(); return true; }
  if (typeof crMsgReasoningPopover !== 'undefined' && crMsgReasoningPopover) { closeCrMsgReasoningPopover(); return true; }
  if (document.getElementById('crPlusMenu')?.classList.contains('show')) { crClosePlusMenu(); return true; }
  if (document.getElementById('crTransferDialogOverlay')?.classList.contains('show')) { crCloseTransferDialog(); return true; }
  if (document.getElementById('crWalletPanelOverlay')?.classList.contains('show')) { crCloseWalletPanel(); return true; }
  if (document.getElementById('gcReflectOverlay')?.classList.contains('show')) {
    window.GroupChatUpgrade?.closeReflectModal?.();
    return true;
  }
  if (document.getElementById('gcCreateGroupOverlay')?.classList.contains('show')) {
    window.GroupChatUpgrade?.closeCreateGroupDialog?.();
    return true;
  }
  if (document.getElementById('crToyEditorOverlay')?.classList.contains('show')) { crToyCloseEditor(); return true; }
  if (document.getElementById('crIntimacyPreviewModal')?.classList.contains('show')) { crCloseIntimacyPreview(); return true; }
  if (document.getElementById('crWhisperModal')?.classList.contains('show')) { crCloseWhisper(); return true; }
  if (document.getElementById('crStarredModal')?.classList.contains('show')) { closeCrStarredPanel(); return true; }
  if (document.getElementById('crSysLogModal')?.classList.contains('show')) { crCloseSystemLog(); return true; }
  const memSource = document.getElementById('memSourceOverlay');
  if (memSource && memSource.style.display && memSource.style.display !== 'none') { closeMemSource(); return true; }
  if (document.getElementById('memoryOverlay')?.classList.contains('active')) { closeMemory(); return true; }
  if (document.getElementById('personaOverlay')?.classList.contains('active')) { crClosePersona(); return true; }
  if (document.getElementById('settingsOverlay')?.classList.contains('active')) { closeSettings(); return true; }
  if (typeof chatroomSidebarSearch !== 'undefined' && chatroomSidebarSearch?.isOpen?.()) {
    chatroomSidebarSearch.close();
    return true;
  }
  if (typeof chatSearchPanel !== 'undefined' && chatSearchPanel?.classList.contains('show')) { closeChatSearch(); return true; }
  if (typeof sidebarMobile !== 'undefined' && sidebarMobile?.matches && typeof sidebar !== 'undefined' && sidebar?.classList.contains('open')) {
    closeSidebar();
    return true;
  }
  return false;
};

window.AionMessageNotifications?.watchConversation('chatroom', messagesEl, () => {
  if (crPeerDmSelected) return null;
  if (crRenderedRoomId !== currentRoom?.id) return null;
  if (typeof crHistoryPager !== 'undefined' && (crHistoryPager?.jumping || crHistoryPager?.hasNewer)) return null;
  return { id: currentRoom?.id, kind: currentRoom?.type === 'connor_1v1' ? 'lumi' : 'chatroom', messages: Object.values(crMessagesById) };
});
window.AionMessageNotifications?.watchScopes?.(() => {
  if (Array.isArray(rooms) && rooms.length && !crPeerDmSelected) renderRoomList();
});
