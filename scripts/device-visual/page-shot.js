#!/usr/bin/env node
// 按需单页审美自审截图脚本（不进日常测试门禁，不连小家服务、不读 aion-chat/data）。
// 用法示例：
//   node scripts/device-visual/page-shot.js --html aion-chat/static/steward-life-memory.html \
//     --url "/life-memory?room=demo" --mock D:\Temp\mock.json --click ".entry-open" --wait "#card[open]" \
//     --out D:\Temp\life-memory-shots
'use strict';

const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { ROOT, STATIC, PUBLIC, loadPlaywright } = require('./chat-fixtures');

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.js': 'application/javascript; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.webp': 'image/webp',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.woff2': 'font/woff2',
};

const PRESET_VIEWPORTS = {
  desktop: { width: 1280, height: 800 },
  mobile: { width: 343, height: 764 },
};

function parseArgs(argv) {
  const args = {
    html: '',
    url: '/preview',
    mock: '',
    themes: ['light'],
    viewports: ['desktop', 'mobile'],
    waitReady: '',
    click: '',
    waitAfterClick: '',
    secondClick: '',
    waitAfterSecondClick: '',
    out: path.join(os.tmpdir(), 'riverfold-page-shot'),
  };
  for (let i = 0; i < argv.length; i++) {
    const key = argv[i];
    const next = () => {
      if (i + 1 >= argv.length) throw new Error(`参数 ${key} 缺少值`);
      return argv[++i];
    };
    if (key === '--html') args.html = next();
    else if (key === '--url') args.url = next();
    else if (key === '--mock') args.mock = next();
    else if (key === '--themes') args.themes = next().split(',').map((s) => s.trim()).filter(Boolean);
    else if (key === '--viewports') args.viewports = next().split(',').map((s) => s.trim()).filter(Boolean);
    else if (key === '--wait-ready') args.waitReady = next();
    else if (key === '--click') args.click = next();
    else if (key === '--wait') args.waitAfterClick = next();
    else if (key === '--second-click') args.secondClick = next();
    else if (key === '--second-wait') args.waitAfterSecondClick = next();
    else if (key === '--out') args.out = next();
    else if (key === '--help' || key === '-h') {
      console.log([
        '用法: node scripts/device-visual/page-shot.js --html <html路径> [选项]',
        '  --url <路径与查询参数>      页面路由地址（默认 /preview）',
        '  --mock <json路径>          合成接口映射（{"/api/...": <响应体>}，按最长前缀/包含匹配）',
        '  --themes light,dark        要截的主题（默认 light）',
        '  --viewports desktop,mobile 视口（desktop=1280x800, mobile=343x764 Find N3 外屏，或 WxH）',
        '  --wait-ready <selector>    首屏就绪等待选择器',
        '  --click <selector>         首屏截图后点击（如打开详情弹窗），再截一张 *-after.png',
        '  --wait <selector>          --click 后等待选择器',
        '  --second-click <selector>  第二段点击（如触发删除确认弹窗），再截一张 *-after2.png',
        '  --second-wait <selector>   --second-click 后等待选择器',
        '  --out <目录>               截图输出目录（默认系统临时目录 riverfold-page-shot）',
      ].join('\n'));
      process.exit(0);
    } else {
      throw new Error(`未知参数: ${key}`);
    }
  }
  if (!args.html) throw new Error('必须指定 --html <文件路径>');
  if (!args.themes.length || args.themes.some(theme => theme !== 'light' && theme !== 'dark')) {
    throw new Error('--themes 只接受 light、dark 或以逗号分隔的组合');
  }
  return args;
}

function parseViewport(spec) {
  if (PRESET_VIEWPORTS[spec]) return { name: spec, ...PRESET_VIEWPORTS[spec] };
  const m = /^(\d+)x(\d+)$/i.exec(spec);
  if (!m) throw new Error(`无效视口: ${spec}`);
  return { name: spec, width: Number(m[1]), height: Number(m[2]) };
}

function resolveFile(relPath) {
  const full = path.isAbsolute(relPath) ? relPath : path.resolve(ROOT, relPath);
  if (!fs.existsSync(full)) throw new Error(`文件不存在: ${full}`);
  return full;
}

function matchMock(mocks, pathname) {
  let best = null;
  for (const [pattern, payload] of Object.entries(mocks)) {
    if (pathname === pattern || pathname.startsWith(pattern) || pathname.includes(pattern)) {
      if (!best || pattern.length > best[0].length) best = [pattern, payload];
    }
  }
  return best ? best[1] : null;
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  const htmlFile = resolveFile(args.html);
  const mocks = args.mock ? JSON.parse(fs.readFileSync(resolveFile(args.mock), 'utf8')) : {};
  const viewports = args.viewports.map(parseViewport);
  fs.mkdirSync(args.out, { recursive: true });

  const targetUrl = new URL(args.url, 'http://riverfold.local');
  const { chromium } = loadPlaywright();
  const browser = await chromium.launch({ headless: true, channel: 'chrome' });
  const report = { html: path.relative(ROOT, htmlFile), shots: [], errors: [] };

  try {
    for (const vp of viewports) {
      for (const theme of args.themes) {
        const ctx = await browser.newContext({ viewport: { width: vp.width, height: vp.height }, colorScheme: theme });
        const page = await ctx.newPage();
        const pageErrors = [];
        page.on('pageerror', (err) => pageErrors.push(`pageerror: ${err.message}`));
        page.on('console', (msg) => {
          if (msg.type() === 'error') pageErrors.push(`console.error: ${msg.text()}`);
        });

        await page.addInitScript((t) => {
          try { localStorage.setItem('aion_chat_theme', t); } catch {}
        }, theme);

        await page.routeWebSocket('**/ws*', () => {});

        await page.route('**/*', async (route) => {
          const url = new URL(route.request().url());
          if (url.origin !== 'http://riverfold.local') return route.abort();
          if (url.pathname === targetUrl.pathname) {
            return route.fulfill({ status: 200, contentType: 'text/html; charset=utf-8', body: fs.readFileSync(htmlFile) });
          }
          if (url.pathname.startsWith('/static/') || url.pathname.startsWith('/public/')) {
            const base = url.pathname.startsWith('/static/') ? STATIC : PUBLIC;
            const rel = url.pathname.replace(/^\/(?:static|public)\//, '');
            const full = path.resolve(base, rel);
            if (full.startsWith(base) && fs.existsSync(full) && fs.statSync(full).isFile()) {
              return route.fulfill({
                status: 200,
                contentType: MIME[path.extname(full).toLowerCase()] || 'application/octet-stream',
                body: fs.readFileSync(full),
              });
            }
            pageErrors.push(`404: ${url.pathname}`);
            return route.fulfill({ status: 404, body: 'Not Found' });
          }
          const mocked = matchMock(mocks, url.pathname);
          if (mocked !== null) {
            return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(mocked) });
          }
          return route.fulfill({ status: 200, contentType: 'application/json', body: '{}' });
        });

        await page.goto(targetUrl.toString(), { waitUntil: 'networkidle' });
        if (args.waitReady) await page.waitForSelector(args.waitReady, { timeout: 6000 });
        await page.waitForTimeout(180);

        const prefix = `${vp.name}-${theme}`;
        const basePng = path.join(args.out, `${prefix}.png`);
        await page.screenshot({ path: basePng });

        const probe = await page.evaluate(() => {
          const cs = getComputedStyle(document.body);
          const metaTheme = document.querySelector('meta[name="theme-color"]')?.getAttribute('content') || '';
          const overflowX = document.documentElement.scrollWidth > window.innerWidth + 1;
          return {
            pageTheme: document.documentElement.dataset.pageTheme || '',
            theme: document.body.dataset.theme || '',
            metaTheme,
            overflowX,
            vars: {
              bg: cs.getPropertyValue('--bg').trim(),
              surface: cs.getPropertyValue('--surface').trim(),
              border: cs.getPropertyValue('--border').trim(),
              accent: cs.getPropertyValue('--accent').trim(),
              accentSolid: cs.getPropertyValue('--accent-solid').trim(),
              text: cs.getPropertyValue('--text').trim(),
            },
          };
        });

        const files = [basePng];
        if (args.click) {
          await page.click(args.click);
          if (args.waitAfterClick) await page.waitForSelector(args.waitAfterClick, { timeout: 6000 });
          await page.waitForTimeout(180);
          const afterPng = path.join(args.out, `${prefix}-after.png`);
          await page.screenshot({ path: afterPng });
          files.push(afterPng);
        }
        if (args.secondClick) {
          await page.click(args.secondClick);
          if (args.waitAfterSecondClick) await page.waitForSelector(args.waitAfterSecondClick, { timeout: 6000 });
          await page.waitForTimeout(180);
          const after2Png = path.join(args.out, `${prefix}-after2.png`);
          await page.screenshot({ path: after2Png });
          files.push(after2Png);
        }

        report.shots.push({ key: prefix, files, probe, errors: pageErrors });
        if (pageErrors.length) report.errors.push({ key: prefix, errors: pageErrors });
        await ctx.close();
      }
    }
  } finally {
    await browser.close();
  }

  console.log(JSON.stringify(report, null, 2));
  if (report.errors.length) process.exit(1);
}

main().catch((err) => {
  console.error(err.stack || String(err));
  process.exit(1);
});
