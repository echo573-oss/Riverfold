// 真机（现役小家 APK 的 WebView）聊天页前后对照与折叠屏烟测。
// 隔离：手机经 adb reverse 只访问本机临时端口；页面与接口全是合成数据。不装包、不卸载、不清数据、不改系统设置，
// 结束后移除端口转发，并按桌面图标方式重新打开小家（按它自己保存的地址连回平时的服务）。
//
// node scripts/device-visual/chat-device-diff.js --before origin/main [--after <目录或提交>] [--out <目录>] [--only <场景正则>] [--serial <设备>]
// node scripts/device-visual/chat-device-diff.js --fold-watch lan-dark [--changes 2] [--after ...]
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
const PKG = 'com.aion.chat';
const adb = (...args) => execFileSync(ADB, [...(opts.serial ? ['-s', opts.serial] : []), ...args], { timeout: 60000, maxBuffer: 64 * 1024 * 1024 });
const sleep = ms => new Promise(r => setTimeout(r, ms));

let state = { root: BEFORE, scene: null };
let lastReport = null;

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
    fetch('/report', { method: 'POST', body: JSON.stringify({ dpr: devicePixelRatio, w: innerWidth, h: innerHeight, sheets,
      scrollW: document.documentElement.scrollWidth, input: r && { x: r.x, y: r.y, w: r.width, h: r.height } }) });
  };
  report();
  addEventListener('resize', () => setTimeout(report, 600));
}, 2200));
</script>`;

// 小家 APK 的共享资源缓存按路径（忽略 ?v=）拦截 /chat、/chatroom 与 /static/*，会换成手机上的现役版本，
// 造成“前后两张一样”的假通过。所以测试页挂在 /visual/ 下，页面里的 /static/ 引用改走 /vstatic/；
// 每个场景回报的 sheets 用来核对前后确实加载了各自那一份样式。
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
function checkCapture(info, label) {
  const out = [];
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
  const out = [...checkCapture(entry.before, '施工前'), ...checkCapture(entry.after, '施工后')];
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
  const p = new URL(req.url, 'http://127.0.0.1').pathname;
  const send = (status, body, type) => { res.writeHead(status, { 'Content-Type': type, 'Cache-Control': 'no-store' }); res.end(body); };
  if (req.method === 'POST' && p === '/report') {
    let body = '';
    req.on('data', c => { body += c; });
    req.on('end', () => { try { lastReport = JSON.parse(body); } catch (_) {} send(200, '{}', 'application/json'); });
    return;
  }
  if (req.method === 'POST') return send(200, '{}', 'application/json');
  if (p === '/visual/chat' || p === '/visual/chatroom') return send(200, sceneHtml(p.slice('/visual/'.length)), 'text/html; charset=utf-8');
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

async function load(scene) {
  lastReport = null;
  adb('shell', 'am', 'start', '-S', '-W', '-n', `${PKG}/.WebViewActivity`, '--es', 'url', `http://127.0.0.1:${PORT}/visual${fx.PAGES[scene.pageKey].url}`);
  for (let i = 0; i < 40 && !lastReport; i++) await sleep(250);
  await sleep(700);
  ensureUnlocked();
  if (!/mCurrentFocus=[^\n]*com\.aion\.chat/.test(adb('shell', 'dumpsys', 'window').toString())) throw new Error('小家不在前台，未保存截图');
  if (!lastReport) throw new Error(`${scene.name}：页面没有回报，可能没加载成功`);
}

async function capture(scene, tag) {
  await load(scene);
  const screen = isClosed() ? 'outer' : 'inner';
  const name = label => path.join(OUT, `${screen}-${scene.name}${label}.${tag}.png`);
  const px = grab(name(''));
  const info = { report: lastReport, screen, png: `${px.w}x${px.h}` };
  if (scene.keyboard && lastReport.input) {
    const r = lastReport.input, dpr = lastReport.dpr;
    // WebView 贴底铺满时，页面顶部到屏幕顶部的差即状态栏高度
    const offsetY = Math.max(0, px.h - Math.round(lastReport.h * dpr));
    adb('shell', 'input', 'tap', String(Math.round((r.x + r.w / 2) * dpr)), String(Math.round((r.y + r.h / 2) * dpr) + offsetY));
    await sleep(1600);
    info.keyboardAfterTap = keyboardShown();
    grab(name('-kbd-open'));
    adb('shell', 'input', 'keyevent', '4');
    await sleep(1200);
    info.keyboardAfterBack = keyboardShown();
    grab(name('-kbd-closed'));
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
    const px = grab(path.join(OUT, `fold-${n}-${closed ? 'outer' : 'inner'}-${scene.name}.png`));
    const r = lastReport;
    const issues = [];
    // 折叠/展开后必须收到页面的新回报，且视口真的变了；否则拿到的是旧数据，不能判定布局已恢复。
    if (!r) issues.push('屏幕切换后页面没有发出新的回报');
    else {
      if (prev && r.w === prev.w && r.h === prev.h) issues.push(`屏幕切换后视口没变（${r.w}x${r.h}）`);
      if (r.scrollW > r.w + 1) issues.push(`页面横向溢出：内容宽 ${r.scrollW} > 视口 ${r.w}`);
      if (Math.abs(Math.round(r.w * r.dpr) - px.w) > 2) issues.push(`视口宽 ${r.w}×${r.dpr} 与截图宽 ${px.w} 不符，页面可能没铺满当前屏`);
      issues.push(...checkCapture({ report: r }, `第 ${n} 张`));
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
    if (!/mCurrentFocus=[^\n]*com\.aion\.chat/.test(adb('shell', 'dumpsys', 'window').toString())) {
      log.push({ n, issues: ['切屏/解锁后小家不在前台'] });
      console.log(`INVALID 第 ${n} 张：切屏/解锁后小家不在前台，未截图`);
      continue;
    }
    shot(n);
  }
  return log;
}

// 收尾只做一次：移除端口转发、关掉本机临时服务、写日志，并按桌面图标方式重新打开小家。
let cleaned = false;
let touched = false; // 还没动过手机（参数错误、没设备）时，收尾不重启小家
let log = [];
function cleanup() {
  if (cleaned || !touched) return;
  cleaned = true;
  try { adb('reverse', '--remove', `tcp:${PORT}`); } catch (_) {}
  try { server.closeAllConnections?.(); server.close(); } catch (_) {}
  try { fs.writeFileSync(path.join(OUT, 'device-log.json'), JSON.stringify(log, null, 1)); } catch (_) {}
  try { adb('shell', 'am', 'force-stop', PKG); adb('shell', 'monkey', '-p', PKG, '-c', 'android.intent.category.LAUNCHER', '1'); } catch (_) {}
  console.log(`截图与 device-log.json 在 ${OUT}`);
}
for (const sig of ['SIGINT', 'SIGTERM']) process.on(sig, () => { console.error(`收到 ${sig}，收尾后退出`); cleanup(); process.exit(130); });

(async () => {
  const selected = SCENES.filter(s => !opts.only || new RegExp(opts.only).test(s.name));
  if (!opts.foldWatch && !selected.length) throw new Error(`--only ${opts.only} 没有匹配到任何场景。可用：${SCENES.map(s => s.name).join(' ')}`);
  if (!/\tdevice\b/.test(adb('devices').toString())) throw new Error('没有已授权的设备，请在手机上允许 USB 调试。');
  await new Promise(r => server.listen(PORT, '127.0.0.1', r));
  let invalid = 0;
  touched = true;
  try {
    adb('reverse', `tcp:${PORT}`, `tcp:${PORT}`);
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
