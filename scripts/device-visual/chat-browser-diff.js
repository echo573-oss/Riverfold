// 聊天页前端改造的浏览器前后对照：同一合成数据、视口、主题、皮肤下分别加载两份 static/，
// 比较全部元素（含 ::before/::after）的计算样式与布局，并各存一张截图（再用 pixel-diff.py 比像素）。
// 隔离：页面与接口在浏览器内拦截，只读两份静态目录，不连小家服务、不读真实数据、不调模型。
//
// node scripts/device-visual/chat-browser-diff.js --before origin/main [--after <目录或提交>] [--out <目录>]
//      [--only <场景正则>] [--expect <允许的差异正则>] [--self-check]
//   --before / --after：static 目录，或 git 提交 / 分支（自动导出到临时目录）；--after 默认当前工作区。
//   --self-check：两边都用 --before，先确认这批场景自比为零差异（排查时序噪声）。
//   退出码：0 全部一致；1 有差异、页面没正常起来（脚本报错 / 样式或脚本 404 / 消息未渲染）、没匹配到场景或参数错误。
'use strict';
const fs = require('node:fs');
const path = require('node:path');
const fx = require('./chat-fixtures.js');

const opts = fx.parseArgs(process.argv.slice(2), { before: '', after: '', out: '', only: '', expect: '', selfCheck: false });
if (!opts.before) throw new Error('需要 --before（static 目录或 git 提交）');
const BEFORE = fx.resolveStatic(opts.before);
const AFTER = opts.selfCheck ? BEFORE : fx.resolveStatic(opts.after);
const OUT = opts.out || fx.defaultOut('browser');
const EXPECTED = opts.expect ? new RegExp(opts.expect) : null;
fs.mkdirSync(OUT, { recursive: true });
const { chromium } = fx.loadPlaywright();

const VIEWPORTS = {
  desktop: { viewport: { width: 1280, height: 860 }, deviceScaleFactor: 1 },
  mobile: { viewport: { width: 390, height: 844 }, deviceScaleFactor: 2, isMobile: true, hasTouch: true },
};
// 场景名：<页面>-<视口>-<主题>-<皮肤|states|gallery|reducedmotion>
const scenes = [];
for (const pageKey of Object.keys(fx.PAGES)) for (const vp of Object.keys(VIEWPORTS)) for (const theme of ['dark', 'light']) for (const skin of ['default', 'custom']) {
  scenes.push({ name: `${pageKey}-${vp}-${theme}-${skin}`, pageKey, vp, theme, skin, kind: 'page' });
}
for (const pageKey of ['lan', 'lumi']) for (const vp of Object.keys(VIEWPORTS)) for (const theme of ['dark', 'light']) {
  scenes.push({ name: `${pageKey}-${vp}-${theme}-states`, pageKey, vp, theme, skin: 'default', kind: 'states' });
  scenes.push({ name: `${pageKey}-${vp}-${theme}-gallery`, pageKey, vp, theme, skin: 'default', kind: 'gallery' });
}
for (const pageKey of ['lan', 'group']) scenes.push({ name: `${pageKey}-mobile-dark-reducedmotion`, pageKey, vp: 'mobile', theme: 'dark', skin: 'custom', kind: 'page', reducedMotion: 'reduce' });

async function openScene(browser, root, scene) {
  const ctx = await browser.newContext({ ...VIEWPORTS[scene.vp], reducedMotion: scene.reducedMotion || 'no-preference', locale: 'zh-CN', timezoneId: 'Asia/Shanghai' });
  await ctx.addInitScript(({ theme }) => {
    // 固定随机数，让余烬光场等随机装饰两次运行一致
    let seed = 20261224;
    Math.random = () => { seed = (seed * 1664525 + 1013904223) >>> 0; return seed / 4294967296; };
    try { localStorage.clear(); localStorage.setItem('aion_chat_theme', theme); } catch (_) {}
  }, { theme: scene.theme });
  const page = await ctx.newPage();
  await page.clock.setFixedTime(fx.FIXED_NOW);
  page.setDefaultTimeout(8000);
  const errors = [];
  const missing = [];      // 404 的样式/脚本：关键资源，算失败
  const missingOther = []; // 404 的图片等：只记录
  page.on('pageerror', e => errors.push(String(e.message || e)));
  const notFound = p => { (/\.(css|js)$/i.test(p) ? missing : missingOther).push(p); return null; };
  await page.routeWebSocket('**/*', () => {});
  await page.route('**/*', route => {
    const url = new URL(route.request().url());
    if (url.origin !== 'http://visual.test') return route.abort();
    const p = url.pathname;
    if (p === '/chat' || p === '/chatroom') return route.fulfill({ path: path.join(root, p.slice(1) + '.html'), contentType: 'text/html; charset=utf-8' });
    if (fx.FIXTURE_FILES[p]) return route.fulfill({ body: fx.FIXTURE_FILES[p], contentType: 'image/svg+xml' });
    for (const [prefix, dir] of [['/static/', root], ['/public/', fx.PUBLIC]]) {
      if (!p.startsWith(prefix)) continue;
      const f = path.join(dir, decodeURIComponent(p.slice(prefix.length)));
      if (fs.existsSync(f) && fs.statSync(f).isFile()) return route.fulfill({ path: f });
      notFound(p);
      return route.fulfill({ status: 404, body: '' });
    }
    if (p.startsWith('/api/')) {
      if (route.request().method() !== 'GET') return route.fulfill({ json: {} });
      return route.fulfill({ json: fx.apiResponse(p, scene) });
    }
    return route.fulfill({ status: 404, body: '' });
  });
  await page.goto('http://visual.test' + fx.PAGES[scene.pageKey].url, { waitUntil: 'load' });
  // 合成对话至少有 7 条消息；等不到就记为“未渲染”，不让两边同样空白的页面互相比成“一致”。
  const rendered = await page.waitForFunction(() => document.querySelectorAll('#messages > *').length > 2, null, { timeout: 8000 })
    .then(() => true, () => false);
  await page.waitForTimeout(900);
  await page.evaluate(theme => {
    if (typeof window.applyAionTheme === 'function') { try { window.applyAionTheme(theme); } catch (_) {} }
    document.body.dataset.theme = theme;
    document.documentElement.dataset.theme = theme;
    window.dispatchEvent(new Event('resize'));
  }, scene.theme);
  if (scene.kind === 'states') await page.evaluate(fx.STATES_SCRIPT);
  if (scene.kind === 'gallery') await page.evaluate(html => {
    const holder = document.createElement('div');
    holder.id = 'visualGallery';
    holder.innerHTML = html;
    document.getElementById('messages').appendChild(holder);
  }, fx.gallery(fx.PAGES[scene.pageKey].file));
  await settle(page);
  return { ctx, page, errors, missing, missingOther, rendered };
}

// 页面本身没正常起来时，两边“一致”毫无意义：列出原因，场景记为 ERROR。
function problems(tag, s) {
  const out = [];
  if (!s.rendered) out.push(`${tag}：消息列表没有渲染出来`);
  for (const e of s.errors) out.push(`${tag}：页面脚本报错 ${e.slice(0, 160)}`);
  for (const p of s.missing) out.push(`${tag}：关键资源 404 ${p}`);
  return out;
}

// 动画稳定：等字体与图片就绪，把所有动画暂停在第 0 帧，再滚到底。
async function settle(page) {
  await page.waitForTimeout(300);
  await page.evaluate(async () => {
    if (document.fonts && document.fonts.ready) await document.fonts.ready;
    await Promise.all(Array.from(document.images).map(img => img.decode ? img.decode().catch(() => {}) : null));
    for (const a of document.getAnimations()) { try { a.pause(); a.currentTime = 0; } catch (_) {} }
    const m = document.getElementById('messages');
    if (m) m.scrollTop = m.scrollHeight;
  });
  await page.waitForTimeout(120);
}

// 安全提醒层由 security-alert.js 运行时注入（自带样式、插入位置随时序变化），同一份基线自比也会不同，不参与比较。
const ELEMENTS = "[document.documentElement, ...document.querySelectorAll('body, body *')].filter(el => !el.closest('#securityAlertOverlay'))";
async function signatures(page) {
  return page.evaluate(expr => {
    const els = eval(expr);
    // 按属性名排序：自定义属性（--变量）的枚举顺序会随样式表组织变化，但不影响取值。
    const sig = cs => { const a = []; for (let i = 0; i < cs.length; i++) a.push(cs[i] + ':' + cs.getPropertyValue(cs[i])); return a.sort().join('\u0001'); };
    return els.map(el => {
      const r = el.getBoundingClientRect();
      const box = [r.x, r.y, r.width, r.height].map(v => Math.round(v * 2) / 2).join(',');
      return [sig(getComputedStyle(el)), sig(getComputedStyle(el, '::before')), sig(getComputedStyle(el, '::after')), box];
    });
  }, ELEMENTS);
}
async function describe(page, idx) {
  return page.evaluate(([expr, i]) => {
    const el = eval(expr)[i];
    if (!el) return '?';
    const name = e => e.tagName.toLowerCase() + (e.id ? '#' + e.id : '') + (typeof e.className === 'string' && e.className.trim() ? '.' + e.className.trim().split(/\s+/).slice(0, 3).join('.') : '');
    return (el.parentElement ? name(el.parentElement) + ' > ' : '') + name(el);
  }, [ELEMENTS, idx]);
}
function diffProps(a, b) {
  const parse = s => Object.fromEntries(s.split('\u0001').filter(Boolean).map(x => { const k = x.indexOf(':'); return [x.slice(0, k), x.slice(k + 1)]; }));
  const A = parse(a), B = parse(b), out = [];
  for (const k of new Set([...Object.keys(A), ...Object.keys(B)])) if (A[k] !== B[k]) out.push(`${k}: ${A[k]} → ${B[k]}`);
  return out;
}

(async () => {
  console.log(`施工前：${BEFORE}\n施工后：${AFTER}\n输出：${OUT}`);
  const selected = scenes.filter(s => !opts.only || new RegExp(opts.only).test(s.name));
  if (!selected.length) {
    console.error(`--only ${opts.only} 没有匹配到任何场景。可用场景：\n  ${scenes.map(s => s.name).join('\n  ')}`);
    process.exitCode = 1;
    return;
  }
  const browser = await chromium.launch({ headless: true, channel: 'chrome' });
  const report = [];
  let failed = 0, broken = 0;
  try {
    for (const scene of selected) {
      const before = await openScene(browser, BEFORE, scene);
      const after = await openScene(browser, AFTER, scene);
      const issues = [...problems('施工前', before), ...problems('施工后', after)];
      const snap = async label => {
        for (const [tag, s] of [['before', before], ['after', after]]) {
          await s.page.screenshot({ path: path.join(OUT, `${scene.name}${label ? '-' + label : ''}.${tag}.png`), animations: 'disabled', caret: 'hide' });
        }
      };
      const compare = async label => {
        const [sa, sb] = await Promise.all([signatures(before.page), signatures(after.page)]);
        const diffs = [];
        if (sa.length !== sb.length) diffs.push(`元素数量不同：${sa.length} → ${sb.length}`);
        let expected = 0;
        for (let i = 0; i < Math.min(sa.length, sb.length) && diffs.length < 40; i++) {
          for (const [k, pseudo] of [[0, ''], [1, '::before'], [2, '::after']]) {
            if (sa[i][k] === sb[i][k]) continue;
            const changed = diffProps(sa[i][k], sb[i][k]);
            if (EXPECTED && changed.every(d => EXPECTED.test(d))) { expected++; continue; }
            diffs.push(`${await describe(before.page, i)}${pseudo} | ${changed.slice(0, 6).join(' ; ')}`);
          }
          if (sa[i][3] !== sb[i][3]) diffs.push(`${await describe(before.page, i)} | 布局 ${sa[i][3]} → ${sb[i][3]}`);
        }
        return { label: label || 'main', elements: sa.length, diffs, expected };
      };
      const results = [await compare('')];
      await snap('');
      if (scene.kind === 'page') {
        for (const s of [before, after]) await s.page.evaluate(() => { const m = document.getElementById('messages'); if (m) m.scrollTop = 0; });
        await Promise.all([before, after].map(s => s.page.waitForTimeout(150)));
        results.push(await compare('top'));
        await snap('top');
      }
      if (scene.kind === 'gallery') {
        for (const [key, html] of Object.entries(fx.OVERLAYS)) {
          for (const s of [before, after]) await s.page.evaluate(h => {
            document.getElementById('visualOverlay')?.remove();
            const d = document.createElement('div');
            d.id = 'visualOverlay';
            d.innerHTML = h;
            document.body.appendChild(d);
          }, html);
          await Promise.all([before, after].map(s => settle(s.page)));
          results.push(await compare(key));
          await snap(key);
        }
      }
      const bad = results.filter(r => r.diffs.length);
      if (issues.length) broken++;
      else if (bad.length) failed++;
      report.push({ scene: scene.name, status: issues.length ? 'ERROR' : bad.length ? 'DIFF' : 'same', issues, results,
        pageErrors: { before: before.errors.slice(0, 5), after: after.errors.slice(0, 5) },
        missingOther: { before: before.missingOther.slice(0, 10), after: after.missingOther.slice(0, 10) } });
      const tag = issues.length ? 'ERROR' : bad.length ? 'DIFF' : 'same';
      console.log(`${tag.padEnd(5)} ${scene.name}  (${results.map(r => `${r.label}:${r.elements}${r.expected ? `(预期${r.expected})` : ''}`).join(' ')})`);
      for (const i of issues.slice(0, 8)) console.log(`    ${i}`);
      for (const r of bad) for (const d of r.diffs.slice(0, 8)) console.log(`    [${r.label}] ${d}`);
      await before.ctx.close();
      await after.ctx.close();
    }
  } finally {
    await browser.close();
    fs.writeFileSync(path.join(OUT, 'report.json'), JSON.stringify(report, null, 1));
  }
  console.log(`场景 ${report.length}，有差异 ${failed}，页面没正常起来（对比无效）${broken}。截图与 report.json 在 ${OUT}`);
  if (failed || broken) process.exitCode = 1;
})().catch(e => { console.error(e); process.exit(1); });
