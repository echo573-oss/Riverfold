// 真机验收包的 WebView 聊天页前后对照与折叠屏烟测。
// 操作者在验收包打开指定地址；脚本只做 USB 转发、读取状态和截图，不启动或切换任何 APK。
//
// node scripts/device-visual/chat-device-diff.js --before origin/main [--after <目录或提交>] [--out <目录>] [--only <场景正则>] [--serial <设备>]
//   不指定 --only 时只跑浅色场景；--only '.*' 可显式跑完整矩阵。
// node scripts/device-visual/chat-device-diff.js --fold-watch lan-light [--changes 2] [--after ...]
//   --fold-watch：只加载施工后的一个场景，每次检测到折叠/展开就截一张并记录视口宽高，用来看布局能否恢复。
//   截图按当前屏命名 outer-* / inner-*；对比用：python scripts/device-visual/pixel-diff.py <输出目录> --device
'use strict';
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const { execFileSync } = require('node:child_process');
const fx = require('./chat-fixtures.js');

const opts = fx.parseArgs(process.argv.slice(2), { before: '', after: '', out: '', only: '', serial: '', foldWatch: '', changes: '2', wait: '120', port: '18765' });
const AFTER = fx.resolveStatic(opts.after);
const BEFORE = opts.foldWatch ? AFTER : (opts.before ? fx.resolveStatic(opts.before) : null);
if (!BEFORE) throw new Error('需要 --before（static 目录或 git 提交），或用 --fold-watch <场景>');
const OUT = opts.out || fx.defaultOut('device');
fs.mkdirSync(OUT, { recursive: true });
const ADB = fx.findAdb();
const PORT = Number(opts.port);
const PKG = 'com.aion.chat.acceptance';
if (!Number.isInteger(PORT) || PORT < 1024 || PORT > 65535 || PORT === 8080) {
  throw new Error('请选择非 8080 的测试端口（1024–65535）');
}
const waitMs = Number(opts.wait) * 1000;
if (!Number.isFinite(waitMs) || waitMs <= 0) throw new Error('--wait 必须是大于 0 的秒数');
const adb = (...args) => execFileSync(ADB, [...(opts.serial ? ['-s', opts.serial] : []), ...args], { timeout: 60000, maxBuffer: 64 * 1024 * 1024 });
const sleep = ms => new Promise(r => setTimeout(r, ms));

let state = { root: BEFORE, scene: null };
let lastReport = null;
let loadId = 0;

// 页面加载后：设主题 → 按场景加状态/组件/弹层 → 暂停动画 → 回报视口、输入框位置与实际加载的样式表。
const SCENE_SCRIPT = scene => `<script>
try { localStorage.setItem('aion_chat_theme', ${JSON.stringify(scene.theme)}); } catch (_) {}
window.addEventListener('load', () => setTimeout(async () => {
  const kind = ${JSON.stringify(scene.kind)};
  if (typeof window.applyAionTheme === 'function') { try { applyAionTheme(${JSON.stringify(scene.theme)}); } catch (_) {} }
  const box = document.getElementById('messages');
  if (kind === 'states') { ${fx.STATES_SCRIPT} }
  if (kind === 'gallery' && box) { const h = document.createElement('div'); h.id = 'visualGallery'; h.innerHTML = __GALLERY__; box.appendChild(h); }
  if (kind.startsWith('overlay:')) { const d = document.createElement('div'); d.innerHTML = __OVERLAY__; document.body.appendChild(d); }
  await new Promise(r => setTimeout(r, 400));
  for (const a of document.getAnimations()) { try { a.pause(); a.currentTime = 0; } catch (_) {} }
  if (box) box.scrollTop = kind === 'top' ? 0 : box.scrollHeight;
  const report = () => {
    const input = document.getElementById('input');
    const r = input ? input.getBoundingClientRect() : null;
    const sheets = [...document.styleSheets].map(s => s.href || '').filter(Boolean).map(h => { const u = new URL(h); return u.pathname + u.search; });
    fetch('/report', { method: 'POST', body: JSON.stringify({ loadId: new URLSearchParams(location.search).get('visual'), theme: document.body.dataset.theme, dpr: devicePixelRatio, w: innerWidth, h: innerHeight, sheets,
      scrollW: document.documentElement.scrollWidth, input: r && { x: r.x, y: r.y, w: r.width, h: r.height } }) });
  };
  report();
  addEventListener('resize', () => setTimeout(report, 600));
}, 2200));
</script>`;

// APK 共享资源缓存按路径（忽略 ?v=）工作，可能把两侧的 /static/ 样式换成同一份。
// 合成页 HTML 中的 /static/ 引用改走 /vstatic/；场景回报的 sheets 用来核对两侧各自加载的样式。
function sceneHtml(file) {
  const scene = state.scene;
  const html = fs.readFileSync(path.join(state.root, file + '.html'), 'utf8').replace(/(["'(])\/static\//g, '$1/vstatic/');
  const overlay = scene.kind.startsWith('overlay:') ? fx.OVERLAYS[scene.kind.slice(8)] : '';
  const script = SCENE_SCRIPT(scene)
    .replace('__GALLERY__', () => JSON.stringify(scene.kind === 'gallery' ? fx.gallery(fx.PAGES[scene.pageKey].file) : ''))
    .replace('__OVERLAY__', () => JSON.stringify(overlay));
  // 隐藏输入光标：它按时间闪烁，会在截图里留下 3px 宽的随机差异（与浏览器截图的 caret: 'hide' 一致）。
  return html.replace(/<head>/i, () => '<head><style>*{caret-color:transparent!important}</style>' + script);
}

// 证据核对：任何一条不满足，这组截图就算“验证无效”，不能当作通过。
function checkCapture(info, label, theme) {
  const out = [];
  if (info.report?.theme !== theme) out.push(`${label}：页面实际主题 ${info.report?.theme || '未报告'}，预期 ${theme}`);
  const sheets = (info.report && info.report.sheets) || [];
  const css = sheets.filter(h => /\.css(\?|$)/.test(h));
  if (!css.length) out.push(`${label}：没有读到任何样式表`);
  // APK 共享资源缓存只接管 /static/ 与 /public/；样式表留在 /static/ 下就可能被换成手机上的现役版本。
  const cached = css.filter(h => h.startsWith('/static/'));
  if (cached.length) out.push(`${label}：样式仍走 /static/，可能被 APK 缓存顶替：${cached.slice(0, 3).join(', ')}`);
  if (!css.some(h => h.startsWith('/vstatic/'))) out.push(`${label}：没有从本次测试目录（/vstatic/）加载任何样式`);
  return out;
}
function checkPair(scene, entry) {
  const out = [...checkCapture(entry.before, '施工前', scene.theme), ...checkCapture(entry.after, '施工后', scene.theme)];
  if (entry.before.screen !== entry.after.screen || entry.before.png !== entry.after.png) {
    out.push(`前后不在同一块屏：${entry.before.screen} ${entry.before.png} → ${entry.after.screen} ${entry.after.png}`);
  }
  if (BEFORE !== AFTER) {
    const set = s => s.report.sheets.filter(h => /\.css(\?|$)/.test(h)).sort().join('|');
    if (set(entry.before) === set(entry.after)) out.push('施工前后加载的样式表完全相同，没比到两份样式');
  }
  if (scene.keyboard) {
    for (const [tag, s] of [['施工前', entry.before], ['施工后', entry.after]]) {
      if (s.keyboardAfterTap !== true) out.push(`${tag}：点输入框后软键盘没弹出`);
      if (s.keyboardAfterBack !== false) out.push(`${tag}：按返回后软键盘没收起`);
    }
  }
  return out;
}

const TYPES = { '.js': 'text/javascript', '.css': 'text/css', '.png': 'image/png', '.svg': 'image/svg+xml', '.jpg': 'image/jpeg', '.webp': 'image/webp', '.woff2': 'font/woff2', '.json': 'application/json' };
const server = http.createServer((req, res) => {
  const url = new URL(req.url, 'http://127.0.0.1');
  const p = url.pathname;
  const send = (status, body, type) => { res.writeHead(status, { 'Content-Type': type, 'Cache-Control': 'no-store' }); res.end(body); };
  if (req.method === 'POST' && p === '/report') {
    let body = '';
    req.on('data', c => { body += c; });
    req.on('end', () => {
      try {
        const report = JSON.parse(body);
        if (report.loadId === String(loadId)) lastReport = report;
      } catch (_) {}
      send(200, '{}', 'application/json');
    });
    return;
  }
  if (req.method === 'POST') return send(200, '{}', 'application/json');
  if (p === '/chat' && state.scene && url.searchParams.get('visual') === String(loadId)) {
    return send(200, sceneHtml(fx.PAGES[state.scene.pageKey].file), 'text/html; charset=utf-8');
  }
  if (fx.FIXTURE_FILES[p]) return send(200, fx.FIXTURE_FILES[p], 'image/svg+xml');
  for (const [prefix, dir] of [['/vstatic/', state.root], ['/static/', state.root], ['/public/', fx.PUBLIC]]) {
    if (!p.startsWith(prefix)) continue;
    const f = path.resolve(dir, decodeURIComponent(p.slice(prefix.length)));
    if (!f.startsWith(path.resolve(dir)) || !fs.existsSync(f) || !fs.statSync(f).isFile()) return send(404, '', 'text/plain');
    return send(200, fs.readFileSync(f), TYPES[path.extname(f)] || 'application/octet-stream');
  }
  if (p.startsWith('/api/')) return send(200, JSON.stringify(fx.apiResponse(p, state.scene)), 'application/json');
  return send(404, '', 'text/plain');
});

// 场景名：<页面>-<主题>[-skin|-states|-gallery|-top|-keyboard|-overlay-*]
const SCENES = [
  ['lan-dark', 'lan', 'dark', 'default', 'page'], ['lan-light', 'lan', 'light', 'default', 'page'],
  ['lan-dark-top', 'lan', 'dark', 'default', 'top'], ['lan-dark-skin', 'lan', 'dark', 'custom', 'page'],
  ['lan-dark-states', 'lan', 'dark', 'default', 'states'], ['lan-light-gallery', 'lan', 'light', 'default', 'gallery'],
  ['lan-dark-keyboard', 'lan', 'dark', 'default', 'page', true],
  ['lumi-dark', 'lumi', 'dark', 'default', 'page'], ['lumi-light-skin', 'lumi', 'light', 'custom', 'page'],
  ['lumi-dark-states', 'lumi', 'dark', 'default', 'states'], ['lumi-dark-gallery', 'lumi', 'dark', 'default', 'gallery'],
  ['lumi-light-keyboard', 'lumi', 'light', 'default', 'page', true],
  ['group-dark', 'group', 'dark', 'default', 'page'], ['group-light', 'group', 'light', 'default', 'page'],
  ['resident-dark', 'resident', 'dark', 'default', 'page'], ['resident-light-skin', 'resident', 'light', 'custom', 'page'],
  ['lan-dark-overlay-song', 'lan', 'dark', 'default', 'overlay:song'],
  ['lumi-light-overlay-imagesave', 'lumi', 'light', 'default', 'overlay:imagesave'],
  ['lan-dark-overlay-voice', 'lan', 'dark', 'default', 'overlay:voice'],
].map(([name, pageKey, theme, skin, kind, keyboard]) => ({ name, pageKey, theme, skin, kind, keyboard: !!keyboard }));

const isClosed = () => /name='CLOSED'/.test(adb('shell', 'cmd', 'device_state', 'state').toString());
// 折叠屏有内外两块物理屏：合上时截外屏（HWC 0 以外那块），展开时截内屏（HWC 0）。普通手机只有一块。
function activeDisplay(closed) {
  const ids = [...adb('shell', 'dumpsys', 'SurfaceFlinger', '--display-id').toString()
    .matchAll(/Display (\d+) \(HWC display (\d+)\)/g)].map(m => ({ id: m[1], hwc: Number(m[2]) }));
  if (ids.length < 2) return null;
  return (closed ? ids.find(d => d.hwc !== 0) : ids.find(d => d.hwc === 0) || ids[0]).id;
}
function ensureUnlocked() {
  if (/\bshowing=true/.test(adb('shell', 'dumpsys', 'window', 'policy').toString())) throw new Error('手机处于锁屏，请先解锁并保持亮屏（不采集锁屏）。');
}
const keyboardShown = () => /mInputShown=true/.test(adb('shell', 'dumpsys', 'input_method').toString());
const PNG = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);

function grab(file) {
  const closed = isClosed();
  const display = activeDisplay(closed);
  const png = adb('exec-out', 'screencap', '-p', ...(display ? ['-d', display] : []));
  if (!png.subarray(0, 8).equals(PNG)) throw new Error('截图不是 PNG');
  fs.writeFileSync(file, png);
  return { w: png.readUInt32BE(16), h: png.readUInt32BE(20), screen: closed ? 'outer' : 'inner' };
}

function ensureAcceptanceForeground() {
  ensureUnlocked();
  if (!/mCurrentFocus=[^\n]*com\.aion\.chat\.acceptance\//.test(adb('shell', 'dumpsys', 'window').toString())) {
    throw new Error('验收包不在前台，未保存截图');
  }
}

async function waitFor(check) {
  const deadline = Date.now() + waitMs;
  while (!check() && Date.now() < deadline) await sleep(500);
  return Boolean(check());
}

async function load(scene) {
  lastReport = null;
  loadId++;
  const query = new URL(fx.PAGES[scene.pageKey].url, 'http://127.0.0.1').searchParams;
  query.set('visual', String(loadId));
  const url = `http://127.0.0.1:${PORT}/chat?${query}`;
  console.log(`${scene.name}：请在「小家验收」打开 ${url}（${opts.wait} 秒内）`);
  if (!await waitFor(() => lastReport)) throw new Error(`${scene.name}：未收到本轮页面回报`);
  await sleep(700);
  ensureAcceptanceForeground();
}

async function capture(scene, tag) {
  await load(scene);
  const screen = isClosed() ? 'outer' : 'inner';
  const name = label => path.join(OUT, `${screen}-${scene.name}${label}.${tag}.png`);
  const px = grab(name(''));
  const info = { report: lastReport, screen, png: `${px.w}x${px.h}` };
  if (scene.keyboard && lastReport.input) {
    console.log('请点聊天输入框，弹出键盘。');
    info.keyboardAfterTap = await waitFor(keyboardShown);
    if (!info.keyboardAfterTap) return info;
    ensureAcceptanceForeground();
    grab(name('-kbd-open'));
    console.log('请按返回键收起键盘，停留在当前验收页。');
    info.keyboardAfterBack = !await waitFor(() => !keyboardShown());
    ensureAcceptanceForeground();
    if (!info.keyboardAfterBack) grab(name('-kbd-closed'));
  }
  return info;
}

async function foldWatch(sceneName) {
  const scene = SCENES.find(s => s.name === sceneName);
  if (!scene) throw new Error(`没有这个场景：${sceneName}`);
  state = { root: AFTER, scene };
  await load(scene);
  const log = [];
  let closed = isClosed();
  let prev = null;
  const shot = n => {
    ensureAcceptanceForeground();
    const px = grab(path.join(OUT, `fold-${n}-${closed ? 'outer' : 'inner'}-${scene.name}.png`));
    const r = lastReport;
    const issues = [];
    // 折叠/展开后必须收到页面的新回报，且视口真的变了；否则拿到的是旧数据，不能判定布局已恢复。
    if (!r) issues.push('屏幕切换后页面没有发出新的回报');
    else {
      if (prev && r.w === prev.w && r.h === prev.h) issues.push(`屏幕切换后视口没变（${r.w}x${r.h}）`);
      if (r.scrollW > r.w + 1) issues.push(`页面横向溢出：内容宽 ${r.scrollW} > 视口 ${r.w}`);
      if (Math.abs(Math.round(r.w * r.dpr) - px.w) > 2) issues.push(`视口宽 ${r.w}×${r.dpr} 与截图宽 ${px.w} 不符，页面可能没铺满当前屏`);
      issues.push(...checkCapture({ report: r }, `第 ${n} 张`, scene.theme));
    }
    log.push({ n, screen: px.screen, png: `${px.w}x${px.h}`, report: r, issues });
    console.log(`${issues.length ? 'INVALID' : 'ok     '} 第 ${n} 张：${px.screen} ${px.w}x${px.h} 视口 ${r ? `${r.w}x${r.h} 内容宽 ${r.scrollW}` : '无回报'}`);
    for (const i of issues) console.log(`    ${i}`);
    if (r) prev = r;
  };
  shot(0);
  for (let n = 1; n <= Number(opts.changes); n++) {
    console.log(`请${closed ? '展开' : '合上'}手机（${opts.wait} 秒内）…`);
    const start = Date.now();
    while (isClosed() === closed) {
      if (Date.now() - start > Number(opts.wait) * 1000) throw new Error('等待折叠/展开超时');
      await sleep(500);
    }
    closed = !closed;
    lastReport = null;
    // 合上 Find N3 会锁外屏：等用户解锁（不改系统设置、不采集锁屏），再等页面回报新尺寸。
    const lockStart = Date.now();
    let prompted = false;
    while (/\bshowing=true/.test(adb('shell', 'dumpsys', 'window', 'policy').toString())) {
      if (!prompted) { console.log(`屏幕已锁，请在${closed ? '外屏' : '内屏'}解锁…`); prompted = true; }
      if (Date.now() - lockStart > Number(opts.wait) * 1000) throw new Error('等待解锁超时');
      await sleep(500);
    }
    for (let i = 0; i < 40 && !lastReport; i++) await sleep(250);
    await sleep(1500);
    if (!/mCurrentFocus=[^\n]*com\.aion\.chat\.acceptance\//.test(adb('shell', 'dumpsys', 'window').toString())) {
      log.push({ n, issues: ['切屏/解锁后小家不在前台'] });
      console.log(`INVALID 第 ${n} 张：切屏/解锁后小家不在前台，未截图`);
      continue;
    }
    shot(n);
  }
  return log;
}

// 收尾只做一次：移除本工具建立的转发、关闭临时服务并写日志。
let cleaned = false;
let reversed = false;
let log = [];
function cleanup() {
  if (cleaned) return;
  cleaned = true;
  if (reversed) {
    try { adb('reverse', '--remove', `tcp:${PORT}`); } catch (_) {}
  }
  try { server.closeAllConnections?.(); server.close(); } catch (_) {}
  try { fs.writeFileSync(path.join(OUT, 'device-log.json'), JSON.stringify(log, null, 1)); } catch (_) {}
  console.log(`截图与 device-log.json 在 ${OUT}`);
}
for (const sig of ['SIGINT', 'SIGTERM']) process.on(sig, () => { console.error(`收到 ${sig}，收尾后退出`); cleanup(); process.exit(130); });

(async () => {
  const only = opts.only ? new RegExp(opts.only) : null;
  const selected = SCENES.filter(s => only ? only.test(s.name) : s.theme === 'light');
  if (!opts.foldWatch && !selected.length) throw new Error(`--only ${opts.only} 没有匹配到任何场景。可用：${SCENES.map(s => s.name).join(' ')}`);
  if (!/\tdevice\b/.test(adb('devices').toString())) throw new Error('没有已授权的设备，请在手机上允许 USB 调试。');
  if (!adb('shell', 'pm', 'path', PKG).toString().includes('package:')) {
    throw new Error('请先安装独立的「小家验收」APK，脚本不会使用现役 APK');
  }
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(PORT, '127.0.0.1', resolve);
  });
  let invalid = 0;
  try {
    adb('reverse', '--no-rebind', `tcp:${PORT}`, `tcp:${PORT}`);
    reversed = true;
    ensureUnlocked();
    if (opts.foldWatch) {
      log = await foldWatch(opts.foldWatch);
      invalid = log.filter(x => x.issues.length).length;
    } else for (const scene of selected) {
      const entry = { scene: scene.name };
      for (const [tag, root] of [['before', BEFORE], ['after', AFTER]]) {
        state = { root, scene };
        entry[tag] = await capture(scene, tag);
      }
      entry.issues = checkPair(scene, entry);
      if (entry.issues.length) invalid++;
      log.push(entry);
      // 只列前后不同的样式表：两列都空说明前后加载的是同一组文件（例如被 APK 缓存顶替），对比无效。
      const names = s => s.report.sheets.filter(h => /\.css(\?|$)/.test(h)).map(h => h.split('/').pop());
      const b = names(entry.before), a = names(entry.after);
      const onlyB = b.filter(x => !a.includes(x)), onlyA = a.filter(x => !b.includes(x));
      const kbd = entry.after.keyboardAfterTap === undefined ? '' : ` 键盘 前[${entry.before.keyboardAfterTap}/${entry.before.keyboardAfterBack}] 后[${entry.after.keyboardAfterTap}/${entry.after.keyboardAfterBack}]`;
      console.log(`${entry.issues.length ? 'INVALID' : 'ok     '} ${entry.after.screen} ${scene.name}: 样式表 共${a.length} 仅施工前[${onlyB.join(',')}] 仅施工后[${onlyA.join(',')}]${kbd}`);
      for (const i of entry.issues) console.log(`    ${i}`);
    }
  } finally {
    cleanup();
  }
  const total = opts.foldWatch ? log.length : selected.length;
  console.log(`共 ${total} 组，验证无效 ${invalid} 组。像素对比：python scripts/device-visual/pixel-diff.py ${OUT} --device`);
  if (invalid) process.exitCode = 1;
})().catch(e => { console.error(e.message || e); cleanup(); process.exitCode = 1; });
