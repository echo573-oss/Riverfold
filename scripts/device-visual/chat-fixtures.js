// 聊天页视觉对照的公共部分：合成数据、场景、接口替身，以及“施工前”样式目录与依赖的定位。
// 只含合成内容；不连小家服务、不读 aion-chat/data。
'use strict';
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { execFileSync } = require('node:child_process');

const ROOT = path.resolve(__dirname, '..', '..');
const STATIC = path.join(ROOT, 'aion-chat', 'static');
const PUBLIC = path.join(ROOT, 'public');

// ---------- 依赖定位 ----------
function loadPlaywright() {
  const candidates = [process.env.PLAYWRIGHT_PATH, 'playwright',
    // 与 scripts/run-tests.ps1 的 Get-PlaywrightCachePath 一致
    path.join(os.homedir(), '.cache', 'codex-runtimes', 'codex-primary-runtime', 'dependencies', 'node', 'node_modules', 'playwright')];
  for (const c of candidates.filter(Boolean)) {
    try { return require(c); } catch (_) {}
  }
  throw new Error('找不到 Playwright：请设置 PLAYWRIGHT_PATH，或先让 scripts/run-tests.ps1 -PreflightOnly -Profile browser 通过。');
}

function findAdb() {
  const exe = process.platform === 'win32' ? 'adb.exe' : 'adb';
  if (process.env.ADB) return process.env.ADB;
  const homes = [process.env.ANDROID_HOME, process.env.ANDROID_SDK_ROOT];
  try {
    const props = fs.readFileSync(path.join(ROOT, 'AionApp', 'local.properties'), 'utf8');
    const m = props.match(/^sdk\.dir=(.+)$/m);
    if (m) homes.push(m[1].trim().replace(/\\:/g, ':').replace(/\\\\/g, '\\'));
  } catch (_) {}
  for (const h of homes.filter(Boolean)) {
    const p = path.join(h, 'platform-tools', exe);
    if (fs.existsSync(p)) return p;
  }
  return exe;
}

// --before / --after 可以给目录，也可以给 git 提交或分支名（自动导出 aion-chat/static 到临时目录）。
function resolveStatic(arg, fallback = STATIC) {
  if (!arg) return fallback;
  if (fs.existsSync(arg) && fs.statSync(arg).isDirectory()) return path.resolve(arg);
  const sha = execFileSync('git', ['-C', ROOT, 'rev-parse', '--verify', `${arg}^{commit}`], { timeout: 30000 }).toString().trim();
  const base = path.join(os.tmpdir(), 'riverfold-visual-static');
  const dir = path.join(base, sha.slice(0, 12));
  const marker = path.join(dir, '.complete');
  const out = path.join(dir, 'aion-chat', 'static');
  // 只复用带完成标记的目录；中断留下的残缺目录直接重导。先解压到临时目录，完整后再改名到位。
  if (!fs.existsSync(marker) || fs.readFileSync(marker, 'utf8').trim() !== sha) {
    fs.rmSync(dir, { recursive: true, force: true });
    const work = path.join(base, `${sha.slice(0, 12)}.partial-${process.pid}`);
    fs.rmSync(work, { recursive: true, force: true });
    fs.mkdirSync(work, { recursive: true });
    const tar = path.join(work, 'static.tar');
    execFileSync('git', ['-C', ROOT, 'archive', '--format=tar', '-o', tar, sha, 'aion-chat/static'], { timeout: 120000 });
    execFileSync('tar', ['-xf', tar, '-C', work], { timeout: 120000 });
    fs.rmSync(tar, { force: true });
    if (!fs.existsSync(path.join(work, 'aion-chat', 'static', 'chat.html'))) throw new Error(`导出 ${arg} 的 static 不完整`);
    fs.writeFileSync(path.join(work, '.complete'), sha);
    fs.renameSync(work, dir);
  }
  return out;
}

function parseArgs(argv, defaults) {
  const opts = { ...defaults };
  for (let i = 0; i < argv.length; i++) {
    const m = argv[i].match(/^--([\w-]+)(?:=(.*))?$/);
    if (!m) throw new Error(`无法识别的参数：${argv[i]}`);
    const key = m[1].replace(/-(\w)/g, (_, c) => c.toUpperCase());
    if (!(key in defaults)) throw new Error(`未知参数：--${m[1]}（可用：${Object.keys(defaults).map(k => '--' + k.replace(/[A-Z]/g, c => '-' + c.toLowerCase())).join(' ')}）`);
    if (typeof defaults[key] === 'boolean') opts[key] = m[2] === undefined ? true : m[2] !== 'false';
    else {
      opts[key] = m[2] !== undefined ? m[2] : argv[++i];
      if (opts[key] === undefined || String(opts[key]).startsWith('--')) throw new Error(`--${m[1]} 缺少取值`);
    }
  }
  return opts;
}

function defaultOut(kind) {
  const stamp = new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19);
  return path.join(os.tmpdir(), 'riverfold-visual', `${kind}-${stamp}`);
}

// ---------- 合成数据 ----------
const FIXED_NOW = Date.parse('2026-06-01T20:30:00+08:00');
const svg = (w, h, a, b) => `<svg xmlns="http://www.w3.org/2000/svg" width="${w}" height="${h}" viewBox="0 0 ${w} ${h}"><defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="${a}"/><stop offset="1" stop-color="${b}"/></linearGradient></defs><rect width="${w}" height="${h}" fill="url(#g)"/></svg>`;
const FIXTURE_FILES = {
  '/fixture/photo.svg': svg(640, 480, '#c9a27e', '#4f6d7a'),
  '/fixture/thumb.svg': svg(88, 88, '#9fb4c7', '#e8d5b7'),
  '/fixture/skin-dark.svg': svg(1200, 900, '#1d2238', '#3a2a3f'),
  '/fixture/skin-light.svg': svg(1200, 900, '#f4efe6', '#dfe8f2'),
  '/fixture/avatar-a.svg': svg(64, 64, '#7aa88f', '#2f5d50'),
  '/fixture/avatar-b.svg': svg(64, 64, '#7d9cc9', '#2c3f66'),
  '/fixture/avatar-u.svg': svg(64, 64, '#e3b7a5', '#9a5b4f'),
};
const SKIN = {
  id: 'visual-skin', revision: 1, name: '合成皮肤',
  backgrounds: { chat_dark: '/fixture/skin-dark.svg', chat_light: '/fixture/skin-light.svg',
    chatroom_dark: '/fixture/skin-dark.svg', chatroom_light: '/fixture/skin-light.svg' },
  avatars: { aion: '/fixture/avatar-a.svg', connor: '/fixture/avatar-b.svg', user: '/fixture/avatar-u.svg' },
  icons: {},
};
const LONG = '窗外的云一层一层往东边走，像有人在天上慢慢翻书。'.repeat(9) + 'https://example.com/a/very/long/path/that/should/wrap/nicely/without/overflowing/the/bubble';
const MD = '## 周末计划\n\n1. 上午去**植物园**看新开的花\n2. 中午吃一碗面\n3. 下午 `整理` 照片\n\n> 慢慢来，比较快。\n\n```js\nconst plan = ["花", "面", "照片"];\nconsole.log(plan.join(" → "));\n```\n\n- 记得带伞\n- 记得 [地图](https://example.com)';
const t0 = Date.parse('2026-06-01T19:00:00+08:00');
const iso = i => new Date(t0 + i * 60000).toISOString().replace('Z', '');
const CHAT_MESSAGES = [
  { id: 'v1', role: 'user', content: '今晚想做点什么？' },
  { id: 'v2', role: 'assistant', content: '先陪你把窗台的花浇了。\n[心里嘀咕：她今天看起来有点累。]\n然后我们一起看一会儿书。', reasoning_content: '合成的思考过程，用于检查折叠样式。' },
  { id: 'v3', role: 'assistant', content: '还有一件小事：明天记得带伞。' },
  { id: 'v4', role: 'user', content: LONG },
  { id: 'v5', role: 'assistant', content: MD },
  { id: 'v6', role: 'user', content: '这是今天拍的照片', attachments: ['/fixture/photo.svg'] },
  { id: 'v7', role: 'system', content: '轻轻拍了拍你。', attachments: [{ type: 'pat', actor: 'aion' }, { type: 'system_notice_order', after_msg_id: 'v6', inline_offset: 0 }] },
  { id: 'v8', role: 'assistant', content: '好。那我们就这样定了。' },
].map((m, i) => ({ conv_id: 'visual', created_at: iso(i), reasoning_content: '', attachments: [], ...m }));

const RESIDENT = '6f1f6b1e-2d1c-4a5e-9b3c-1e2f3a4b5c6d';
const ROOMS = [
  { id: 'lumi', type: 'connor_1v1', title: '和 Lumi 私聊', updated_at: 3, members: [{ id: 'user', name: '知' }, { id: 'connor', name: 'Lumi' }] },
  { id: 'res', type: 'connor_1v1', title: '和 小满 私聊', updated_at: 2, members: [{ id: 'user', name: '知' }, { id: RESIDENT, name: '小满' }] },
  { id: 'group', type: 'group', title: '圆桌', updated_at: 1, members: [{ id: 'user', name: '知' }, { id: 'aion', name: '岚' }, { id: 'connor', name: 'Lumi' }] },
];
function roomMessages(roomId) {
  const other = roomId === 'res' ? RESIDENT : 'connor';
  const seq = roomId === 'group'
    ? [['user', '今晚大家想做什么？'], ['aion', '先把窗台的花浇了。\n[心里嘀咕：她今天有点累。]'], ['connor', '我想听你们讲白天的事。'], ['connor', '再补一句：明天记得带伞。'],
      ['user', LONG], ['aion', MD], ['user', '这是今天拍的照片', ['/fixture/photo.svg']], ['connor', '好，那就这样定了。']]
    : [['user', '今晚想做点什么？'], [other, '先陪你把窗台的花浇了。\n[心里嘀咕：她今天看起来有点累。]'], [other, '还有一件小事：明天记得带伞。'],
      ['user', LONG], [other, MD], ['user', '这是今天拍的照片', ['/fixture/photo.svg']], [other, '好。那我们就这样定了。']];
  return seq.map(([sender, content, attachments], i) => ({
    id: `cm_${roomId}_${i}`, room_id: roomId, sender, content, attachments: attachments || [], starred: 0,
    created_at: (t0 + i * 60000) / 1000,
  }));
}

// 两页都用的组件陈列，按页面各自的消息结构包一层。
function gallery(page) {
  const row = page === 'chat'
    ? inner => `<div class="msg-row assistant"><div class="msg-body"><div class="msg-bubbles"><div class="msg-bubble">${inner}</div></div></div></div>`
    : inner => `<div class="message-row connor"><div class="msg-body"><div class="msg-content"><div class="bubble">${inner}</div></div></div></div>`;
  const userRow = page === 'chat'
    ? inner => `<div class="msg-row user"><div class="msg-body"><div class="msg-media">${inner}</div></div></div>`
    : inner => `<div class="message-row user"><div class="msg-body"><div class="msg-content"><div class="msg-media">${inner}</div></div></div></div>`;
  const link = '<a class="link-preview-card" href="#x"><span class="link-preview-thumb"><img class="link-preview-thumb-img" src="/fixture/thumb.svg"></span><span class="link-preview-body"><span class="link-preview-title">一篇关于窗台植物的长文章标题，看看两行截断</span><span class="link-preview-desc">夏天的阳光很好，适合把绿萝挪到靠窗的位置。描述也要两行截断才对。</span><span class="link-preview-source"><img class="link-preview-favicon" src="/fixture/thumb.svg">example.com</span></span></a>';
  const wish = s => `<div class="wish-card-bubbles"><div class="wish-fulfill-card" data-status="${s}"><div class="wish-card-head">心愿<span class="wish-card-state">${s === 'fulfilled' ? '已实现' : '等待中'}</span></div><div class="wish-card-from">来自 知</div><div class="wish-card-content">想要一盆小小的薄荷。</div><div class="wish-card-actions"><button>再想想</button><button${s === 'fulfilled' ? ' disabled' : ''}>帮她实现</button></div><div class="wish-card-hint">提示文字</div></div></div>`;
  return [
    row('<span class="msg-feedback-actions"><button class="msg-feedback-btn">👍</button><button class="msg-feedback-btn active">👎</button><button class="msg-feedback-btn msg-reasoning-btn">💭</button></span>'),
    row('<div class="song-gen-indicator">正在写歌<span class="sg-dots"><span></span><span></span><span></span></span></div>'),
    row('<div class="generated-song-card"><div class="generated-song-main"><div class="generated-song-icon"><span></span></div><div class="generated-song-copy"><div class="generated-song-title">晚风里的窗台</div><div class="generated-song-meta">3:12 · 民谣</div></div></div><div class="generated-song-actions"><button class="generated-song-open">打开播放器</button><audio controls></audio></div></div>'),
    row('<div class="transfer-card"><div class="transfer-card-icon-wrap">¥</div><div class="transfer-card-body"><div class="transfer-card-amount">¥5.20</div><div class="transfer-card-desc">买杯热可可</div></div><div class="transfer-card-footer">小家转账</div></div>'),
    row('<div class="transfer-card deduct"><div class="transfer-card-icon-wrap">¥</div><div class="transfer-card-body"><div class="transfer-card-amount">¥3.00</div><div class="transfer-card-desc">已收款</div></div><div class="transfer-card-footer">小家转账</div></div>'),
    row('<div class="date-summary-card"><div class="date-summary-kicker">约会总结</div><div class="date-summary-title">傍晚的河边散步</div><div class="date-summary-text">走了很久，看了晚霞，买了两支冰淇淋。</div></div>'),
    row(wish('pending')), row(wish('fulfilled')),
    '<div class="msg-media"><div class="lounge-report-card"><div class="lounge-report-kicker">会客厅</div><p>岚刚刚去朋友那里串门回来了。</p><small>共聊了 3 回合</small></div></div>',
    row(`<div class="msg-media">${link}</div>`), userRow(link),
    '<div class="syslog-detail show"><details class="syslog-section" open><summary class="syslog-section-summary">请求参数</summary><div class="syslog-section-body"><div class="syslog-kv-grid"><div class="syslog-kv-row"><span class="syslog-kv-k">模型</span><span class="syslog-kv-v">test-model</span></div></div><span class="syslog-param-badge st-sent">已发送</span><span class="syslog-param-badge st-not_sent">未发送</span><span class="syslog-param-badge st-unsupported">不支持</span><span class="syslog-param-badge st-unavailable">不可用</span><div class="syslog-note">合成说明</div><div class="syslog-tool-list"><div class="syslog-tool-card st-success"><div class="syslog-tool-head"><span class="syslog-tool-seq">#1</span><span class="syslog-tool-mech">mcp</span><span class="syslog-tool-name">search</span><span class="syslog-tool-st st-success">成功</span><span class="syslog-tool-dur">1.2s</span></div><div class="syslog-tool-meta">meta</div><div class="syslog-tool-block"><div class="syslog-tool-lbl">入参</div><pre class="syslog-tool-pre">{"q":"植物"}</pre></div><span class="syslog-trunc-badge">已截断</span></div><div class="syslog-tool-card st-error"><div class="syslog-tool-head"><span class="syslog-tool-st st-error">失败</span><span class="syslog-tool-st st-pending">等待</span></div><div class="syslog-tool-block error"><div class="syslog-tool-lbl">错误</div><pre class="syslog-tool-pre">timeout</pre></div></div></div></div></details></div>',
    '<span class="intimacy-switch-actions"><button class="intimacy-preview-trigger">?</button><button class="intimacy-preview-trigger" disabled>?</button></span>',
    '<div class="voice-mode-row active"><button class="voice-kbd-btn">⌨</button><button class="voice-hold-btn recording">松开 发送</button></div>',
    '<div class="wallet-panel"><div class="wallet-panel-header">钱包<button class="wallet-close-btn">×</button></div><div class="wallet-balance-section"><div class="wallet-balance-label">余额</div><div class="wallet-balance-value">¥100.00</div></div><div class="wallet-tx-header">明细</div><div class="wallet-tx-list"><div class="wallet-tx-item"><div><div class="wallet-tx-desc">热可可</div><div class="wallet-tx-time">06-01 19:00</div></div><div class="wallet-tx-amount positive">+5.20</div></div><div class="wallet-tx-item"><div><div class="wallet-tx-desc">冰淇淋</div><div class="wallet-tx-time">06-01 19:30</div></div><div class="wallet-tx-amount negative">-3.00</div></div></div><div class="wallet-tx-empty">没有更多了</div></div>',
    '<input class="transfer-amount-input" value="5.20"><div style="display:flex;gap:8px"><button class="transfer-btn-cancel">取消</button><button class="transfer-btn-confirm">确认</button></div>',
  ].join('\n');
}
// 固定定位的弹层，逐个叠在页面上
const OVERLAYS = {
  feedback: '<div class="msg-feedback-popover" style="left:20px;top:80px"><div class="msg-feedback-title">哪里不好？</div><textarea>合成反馈</textarea><div class="msg-feedback-footer"><button class="msg-feedback-cancel">取消</button><button class="msg-feedback-submit">提交</button></div></div><div class="msg-reasoning-popover" style="left:20px;top:300px"><div class="msg-reasoning-title">思考过程</div><div class="msg-reasoning-content">合成的思考过程，第一行。\n第二行稍微长一点，看看换行。</div></div>',
  song: '<div class="song-player-overlay active"><div class="song-player-sheet"><button class="song-player-close">×</button><div class="song-player-head"><div class="song-player-cover playing"><span></span></div><div class="song-player-info"><div class="song-player-kicker">生成歌曲</div><div class="song-player-title">晚风里的窗台</div><div class="song-player-meta">民谣 · 3:12</div></div></div><div class="song-player-controls"><button class="song-player-play">播放</button><div class="song-player-progress-wrap"><input type="range" class="song-player-progress" style="--song-progress:35%" value="35"><div class="song-player-time"><span>1:07</span><span>3:12</span></div></div></div><div class="song-player-lyrics-title">歌词</div><div class="song-player-lyrics">风从窗台吹过来\n吹散了白天的尘埃\n<span class="song-player-empty">（合成歌词）</span></div></div></div>',
  imagesave: '<div class="image-save-menu-overlay active"><div class="image-save-menu"><button class="primary">保存原图</button><button>复制链接</button><button>取消</button></div></div>',
  camera: '<div class="camera-overlay show"><div class="camera-preview"><img src="/fixture/photo.svg"></div><div class="camera-bar"><button class="cam-close-btn">×</button><button class="cam-shutter-btn"></button><button class="cam-flip-btn">⟲</button></div></div>',
  voice: '<div class="voice-record-overlay active"><div class="vr-bg"></div><div class="vr-trash-zone hover">🗑</div><div class="vr-timer">0:03</div><div class="vr-hint">松开发送，上滑取消</div></div>',
  starred: '<div class="modal-overlay show" style="display:flex"><div class="modal starred-modal"><h3>星标消息</h3><div class="starred-list"><div class="starred-item"><div class="starred-item-header"><span class="starred-item-conv">合成对话</span><span class="starred-item-time">06-01 19:00</span><button class="starred-item-unstar">取消星标</button></div><div class="starred-item-role">岚</div><div class="starred-item-preview">' + LONG.slice(0, 80) + '</div></div><div class="starred-item"><div class="starred-item-preview">第二条</div></div></div><div class="starred-empty">没有更多了</div></div></div>',
  intimacy: '<div class="modal-overlay show" style="display:flex"><div class="modal intimacy-preview-modal"><div class="intimacy-preview-header"><h3>玩法预览</h3><button>×</button></div><div class="intimacy-preview-content">合成预览内容。</div><div class="intimacy-preview-hint">合成提示</div><button disabled>换一个</button></div></div>',
};

const PAGES = {
  lan: { file: 'chat', url: '/chat?conv=visual' },
  lumi: { file: 'chatroom', url: '/chatroom?room=lumi' },
  group: { file: 'chatroom', url: '/chatroom?room=group' },
  resident: { file: 'chatroom', url: '/chatroom?room=res' },
};

function apiResponse(pathname, scene) {
  const pg = PAGES[scene.pageKey];
  if (pathname === '/api/themes/active') return scene.skin === 'custom' ? SKIN : {};
  if (pathname === '/api/conversations') return [{ id: 'visual', title: '合成对话', model: 'test', updated_at: iso(9) }];
  if (pathname === '/api/conversations/visual/messages') return CHAT_MESSAGES;
  if (pathname === '/api/chatroom/rooms') return ROOMS;
  if (pathname === '/api/chatroom/residents') return [{ id: 'connor', name: 'Lumi' }, { id: RESIDENT, name: '小满' }];
  if (pathname === '/api/chatroom/config') return { ai_name: '岚', connor_name: 'Lumi', user_name: '知' };
  const m = pathname.match(/^\/api\/chatroom\/rooms\/([^/]+)\/messages$/);
  if (m) return roomMessages(m[1]);
  if (pathname === '/api/models') return [];
  return pg.file === 'chat' ? [] : {};
}

// 页面里给“多行输入 + 待发附件 + 消息菜单”状态
const STATES_SCRIPT = `(() => {
  const input = document.getElementById('input');
  if (input) { input.value = '第一行想说的话\\n第二行补充一下\\n第三行，看看输入框会不会自然长高'; input.dispatchEvent(new Event('input', { bubbles: true })); }
  const preview = document.querySelector('#previewArea, .preview-area');
  if (preview) { preview.classList.add('has-files'); preview.innerHTML = '<div class="preview-item"><img src="/fixture/photo.svg"><button class="preview-remove">×</button></div>'; }
  const send = document.getElementById('sendBtn') || document.querySelector('.send-btn');
  if (send) send.classList.add('stop-mode');
  const menu = document.querySelector('#messages .msg-menu, #messages .msg-menu-dropdown');
  if (menu) menu.classList.add('show');
  const row = document.querySelector('#messages .msg-row.assistant, #messages .message-row.connor, #messages .message-row.resident');
  if (row) row.classList.add('star-highlight');
})();`;

module.exports = {
  ROOT, STATIC, PUBLIC, loadPlaywright, findAdb, resolveStatic, parseArgs, defaultOut,
  FIXED_NOW, FIXTURE_FILES, SKIN, CHAT_MESSAGES, RESIDENT, ROOMS, roomMessages, gallery, OVERLAYS, PAGES, apiResponse, STATES_SCRIPT,
};
