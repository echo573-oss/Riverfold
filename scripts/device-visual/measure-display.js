// 轻量只读设备显示与视口测量工具（配合 docs/device-display-profile.md 复测使用）。
// 仅读取显示环境、窗口尺寸、visualViewport 与安全区；不读取聊天内容、不修改页面或系统设置。
//
// 用法：
//   node scripts/device-visual/measure-display.js desktop [--url http://127.0.0.1:8080/chat] [--browser chrome|msedge] [--bookmarks-bar]
//   node scripts/device-visual/measure-display.js android [--pkg com.aion.chat] [--label outer_normal] [--serial <设备>] [--port 9333]
'use strict';
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const http = require('node:http');
const { spawn, execFileSync } = require('node:child_process');
const fx = require('./chat-fixtures.js');

const PROBE_EXPR = `(() => {
  const vv = window.visualViewport;
  const el = document.createElement('div');
  el.style.cssText = 'position:fixed;top:0;left:0;visibility:hidden;pointer-events:none;padding-top:env(safe-area-inset-top,0px);padding-right:env(safe-area-inset-right,0px);padding-bottom:env(safe-area-inset-bottom,0px);padding-left:env(safe-area-inset-left,0px);width:100vw;height:100dvh';
  document.body.appendChild(el);
  const cs = getComputedStyle(el);
  const safeArea = { top: cs.paddingTop, right: cs.paddingRight, bottom: cs.paddingBottom, left: cs.paddingLeft };
  const dvhPx = Math.round(el.getBoundingClientRect().height * 100) / 100;
  const vwPx = Math.round(el.getBoundingClientRect().width * 100) / 100;
  el.style.height = '100vh'; const vhPx = Math.round(el.getBoundingClientRect().height * 100) / 100;
  el.style.height = '100svh'; const svhPx = Math.round(el.getBoundingClientRect().height * 100) / 100;
  el.style.height = '100lvh'; const lvhPx = Math.round(el.getBoundingClientRect().height * 100) / 100;
  el.remove();
  const rectObj = q => {
    const node = typeof q === 'string' ? document.querySelector(q) : q;
    if (!node) return null;
    const r = node.getBoundingClientRect();
    return { x: Math.round(r.x * 10) / 10, y: Math.round(r.y * 10) / 10, w: Math.round(r.width * 10) / 10, h: Math.round(r.height * 10) / 10, bottom: Math.round(r.bottom * 10) / 10 };
  };
  const meta = document.querySelector('meta[name="viewport"]');
  const docR = document.documentElement.getBoundingClientRect();
  const u = new URL(location.href);
  return {
    pathname: u.pathname,
    viewportMeta: meta ? meta.getAttribute('content') : null,
    htmlClass: document.documentElement.className,
    dpr: window.devicePixelRatio,
    screen: {
      width: screen.width, height: screen.height,
      availWidth: screen.availWidth, availHeight: screen.availHeight,
      availLeft: screen.availLeft, availTop: screen.availTop,
      orientationType: screen.orientation ? screen.orientation.type : null,
      orientationAngle: screen.orientation ? screen.orientation.angle : null,
    },
    window: {
      screenX: window.screenX, screenY: window.screenY,
      outerWidth: window.outerWidth, outerHeight: window.outerHeight,
      innerWidth: window.innerWidth, innerHeight: window.innerHeight,
      availHeightMinusInner: screen.availHeight - window.innerHeight,
    },
    docEl: {
      clientWidth: document.documentElement.clientWidth,
      clientHeight: document.documentElement.clientHeight,
      scrollWidth: document.documentElement.scrollWidth,
      scrollHeight: document.documentElement.scrollHeight,
      rectW: Math.round(docR.width * 100) / 100,
      rectH: Math.round(docR.height * 100) / 100,
    },
    visualViewport: vv ? {
      width: Math.round(vv.width * 100) / 100,
      height: Math.round(vv.height * 100) / 100,
      scale: vv.scale,
      offsetLeft: vv.offsetLeft,
      offsetTop: vv.offsetTop,
    } : null,
    cssUnits: { vwPx, vhPx, dvhPx, svhPx, lvhPx },
    safeArea,
    headerRect: rectObj('.chat-header, .top-bar, header, #chatHeader'),
    inputBarRect: rectObj('.input-area, .input-bar, .chat-input-bar, #inputArea'),
    matchMediaPortrait: matchMedia('(orientation: portrait)').matches,
    matchMediaDesktopPortraitRule: matchMedia('(orientation: portrait) and (min-width: 769px) and (min-height: 1000px)').matches,
    matchMediaMobile768: matchMedia('(max-width: 768px)').matches,
    fontSizeRoot: getComputedStyle(document.documentElement).fontSize,
  };
})()`;

const sleep = ms => new Promise(r => setTimeout(r, ms));

function httpGetJson(url) {
  return new Promise((resolve, reject) => {
    http.get(url, { timeout: 4000 }, res => {
      let body = '';
      res.on('data', c => { body += c; });
      res.on('end', () => { try { resolve(JSON.parse(body)); } catch (e) { reject(e); } });
    }).on('error', reject);
  });
}

function connectWs(wsUrl) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(wsUrl);
    let nextId = 1;
    const pending = new Map();
    ws.addEventListener('open', () => resolve({
      send(method, params = {}) {
        const id = nextId++;
        return new Promise((res, rej) => {
          const timer = setTimeout(() => { pending.delete(id); rej(new Error(`CDP timeout: ${method}`)); }, 8000);
          pending.set(id, { res: v => { clearTimeout(timer); res(v); }, rej: e => { clearTimeout(timer); rej(e); } });
          ws.send(JSON.stringify({ id, method, params }));
        });
      },
      close() { try { ws.close(); } catch (_) {} },
    }));
    ws.addEventListener('message', ev => {
      const msg = JSON.parse(ev.data);
      if (msg.id && pending.has(msg.id)) {
        const { res, rej } = pending.get(msg.id);
        pending.delete(msg.id);
        if (msg.error) rej(new Error(JSON.stringify(msg.error)));
        else res(msg.result);
      }
    });
    ws.addEventListener('error', reject);
  });
}

function findDesktopBrowser(kind) {
  const candidates = kind === 'msedge'
    ? [
      'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
      'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
    ]
    : [
      'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
      'C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe',
    ];
  const exe = candidates.find(p => fs.existsSync(p));
  if (!exe) throw new Error(`未找到桌面浏览器 ${kind}，可用 --browser chrome|msedge 或手动安装`);
  return exe;
}

async function runDesktop(opts) {
  const exe = findDesktopBrowser(opts.browser);
  const port = Number(opts.port) || (9444 + Math.floor(Math.random() * 200));
  const userDataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'rf-display-measure-'));
  if (opts.bookmarksBar) {
    fs.mkdirSync(path.join(userDataDir, 'Default'), { recursive: true });
    fs.writeFileSync(path.join(userDataDir, 'Default', 'Preferences'), JSON.stringify({
      bookmark_bar: { show_on_all_tabs: true },
    }));
  }
  // 直启真实浏览器，避免 Playwright 默认注入自动化提示栏影响可用高度。
  const proc = spawn(exe, [
    `--remote-debugging-port=${port}`,
    `--user-data-dir=${userDataDir}`,
    '--no-first-run',
    '--no-default-browser-check',
    '--disable-session-crashed-bubble',
    opts.url,
  ], { stdio: 'ignore' });
  let browserWs = null;
  let pageWs = null;
  try {
    let version = null;
    for (let i = 0; i < 40; i++) {
      try { version = await httpGetJson(`http://127.0.0.1:${port}/json/version`); break; }
      catch (_) { await sleep(250); }
    }
    if (!version) throw new Error('等待浏览器 CDP 端口超时');
    await sleep(1600);
    const targets = await httpGetJson(`http://127.0.0.1:${port}/json`);
    const targetUrlOrigin = new URL(opts.url).origin;
    const pageTarget = targets.find(t => t.type === 'page' && t.url.startsWith(targetUrlOrigin)) || targets.find(t => t.type === 'page');
    browserWs = await connectWs(version.webSocketDebuggerUrl);
    pageWs = await connectWs(pageTarget.webSocketDebuggerUrl);
    const { windowId } = await browserWs.send('Browser.getWindowForTarget', { targetId: pageTarget.id });

    const results = [];
    const seen = new Set();
    for (const c of [{ name: 'screen1', x: 50, y: 50 }, { name: 'screen2', x: 1400, y: 100 }, { name: 'screen2_alt', x: 2000, y: 100 }]) {
      await browserWs.send('Browser.setWindowBounds', { windowId, bounds: { windowState: 'normal', left: c.x, top: c.y, width: 800, height: 600 } });
      await sleep(400);
      const posEv = await pageWs.send('Runtime.evaluate', {
        expression: 'JSON.stringify({sw:screen.width,sh:screen.height,dpr:devicePixelRatio,al:screen.availLeft,at:screen.availTop})',
        returnByValue: true,
      });
      const pos = JSON.parse(posEv.result.value);
      const sig = `${pos.sw}x${pos.sh}@${pos.dpr}:${pos.al},${pos.at}`;
      if (seen.has(sig)) continue;
      seen.add(sig);
      for (const state of ['maximized', 'fullscreen']) {
        await browserWs.send('Browser.setWindowBounds', { windowId, bounds: { windowState: state } });
        await sleep(700);
        const wb = await browserWs.send('Browser.getWindowBounds', { windowId });
        const ev = await pageWs.send('Runtime.evaluate', { expression: PROBE_EXPR, returnByValue: true });
        results.push({ label: `${opts.browser}_${opts.bookmarksBar ? 'bbar_' : ''}${c.name}_${state}`, browserVersion: version.Browser, bookmarksBar: opts.bookmarksBar, cdpWindowBounds: wb.bounds, ...ev.result.value });
      }
      await browserWs.send('Browser.setWindowBounds', { windowId, bounds: { windowState: 'normal' } });
      await sleep(300);
    }
    console.log(JSON.stringify(results, null, 2));
  } finally {
    if (pageWs) pageWs.close();
    if (browserWs) browserWs.close();
    try { proc.kill(); } catch (_) {}
    await sleep(400);
    try { fs.rmSync(userDataDir, { recursive: true, force: true }); } catch (_) {}
  }
}

async function runAndroid(opts) {
  const adbExe = fx.findAdb();
  const adb = (...args) => execFileSync(adbExe, [...(opts.serial ? ['-s', opts.serial] : []), ...args], { timeout: 20000, maxBuffer: 16 * 1024 * 1024 }).toString('utf8');
  const port = Number(opts.port) || 9333;

  const ps = adb('shell', 'ps', '-A');
  const pids = ps.split(/\r?\n/).map(l => l.trim().split(/\s+/)).filter(cols => cols[cols.length - 1] === opts.pkg).map(cols => cols[1]);
  const unix = adb('shell', 'cat', '/proc/net/unix');
  const match = [...unix.matchAll(/@(webview_devtools_remote_(\d+))/g)].find(m => pids.includes(m[2]));
  if (!match) throw new Error(`未找到 ${opts.pkg} 的 WebView 调试端口，请确认已解锁并打开对应页面`);

  const deviceState = adb('shell', 'cmd', 'device_state', 'state').trim();
  const wmSize = adb('shell', 'wm', 'size').trim();
  const wmDensity = adb('shell', 'wm', 'density').trim();
  const navMode = adb('shell', 'settings', 'get', 'secure', 'navigation_mode').trim();
  const fontScale = adb('shell', 'settings', 'get', 'system', 'font_scale').trim();
  const defaultIme = adb('shell', 'settings', 'get', 'secure', 'default_input_method').trim();
  const imeShown = /mInputShown=true/.test(adb('shell', 'dumpsys', 'input_method'));
  const insetsLines = adb('shell', 'dumpsys', 'window', 'displays').split(/\r?\n/).filter(l => /InsetsSource id=.*type=(statusBars|navigationBars|ime|displayCutout)|mDisplayCutout=DisplayCutout/.test(l)).map(l => l.trim()).slice(0, 16);

  let forwarded = false;
  let pageWs = null;
  try {
    adb('forward', '--no-rebind', `tcp:${port}`, `localabstract:${match[1]}`);
    forwarded = true;
    const version = await httpGetJson(`http://127.0.0.1:${port}/json/version`);
    const targets = await httpGetJson(`http://127.0.0.1:${port}/json`);
    const pageTarget = targets.find(t => t.type === 'page') || targets[0];
    if (!pageTarget || !pageTarget.webSocketDebuggerUrl) throw new Error('未找到可调试的 WebView 页面');
    pageWs = await connectWs(pageTarget.webSocketDebuggerUrl);
    const ev = await pageWs.send('Runtime.evaluate', { expression: PROBE_EXPR, returnByValue: true });
    console.log(JSON.stringify({
      label: opts.label,
      timestamp: new Date().toISOString(),
      pkg: opts.pkg,
      browserVersion: version.Browser,
      android: { deviceState, wmSize, wmDensity, navMode, fontScale, defaultIme, imeShown, insetsLines },
      webview: ev.result.value,
    }, null, 2));
  } finally {
    if (pageWs) pageWs.close();
    if (forwarded) {
      try { adb('forward', '--remove', `tcp:${port}`); } catch (_) {}
    }
  }
}

const mode = process.argv[2];
if (mode === 'desktop') {
  const opts = fx.parseArgs(process.argv.slice(3), { url: 'http://127.0.0.1:8080/chat', browser: 'chrome', bookmarksBar: false, port: '' });
  runDesktop(opts).catch(e => { console.error(e.message || e); process.exitCode = 1; });
} else if (mode === 'android') {
  const opts = fx.parseArgs(process.argv.slice(3), { pkg: 'com.aion.chat', label: 'snapshot', serial: '', port: '9333' });
  runAndroid(opts).catch(e => { console.error(e.message || e); process.exitCode = 1; });
} else {
  console.error('用法：node scripts/device-visual/measure-display.js <desktop|android> [选项]');
  process.exitCode = 1;
}
