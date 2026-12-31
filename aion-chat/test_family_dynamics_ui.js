'use strict';

const assert = require('assert');
const fs = require('fs');

const family = fs.readFileSync('static/family-dynamics.html', 'utf8');
const activity = fs.readFileSync('static/activity-logs.html', 'utf8');
const home = fs.readFileSync('static/home.html', 'utf8');
const homeApps = fs.readFileSync('static/home-apps.js', 'utf8');
const privateSpaceAssets = [
  '../public/private-space/board.webp',
  '../public/private-space/aion-door.webp',
  '../public/private-space/connor-door.webp',
  '../public/private-space/day-frame.webp',
  '../public/private-space/night-frame.webp',
];

for (const asset of privateSpaceAssets) {
  assert.ok(fs.existsSync(asset), `${asset} should be packaged with the private-space UI`);
  assert.ok(fs.statSync(asset).size < 350 * 1024, `${asset} should stay mobile-friendly`);
}

assert.match(family, /<html lang="zh-CN" data-page-theme="subpage">/);
assert.match(family, /\.sub-page\{max-width:780px\}/);
assert.match(family, /id="timelinePane"/);
assert.match(family, /id="autonomyControls"/);
assert.doesNotMatch(family, /id="autonomyPane"/);
assert.match(family, /function openTimelineLink\(href\)/);
assert.match(family, /function toggleTimelineExpand\(btn\)/);
const roomsJs = fs.readFileSync('static/rooms.js', 'utf8');
assert.match(roomsJs, /const reqNote = \(params\.get\('note'\) \|\| ''\)\.trim\(\);/);
assert.match(roomsJs, /openNoteDetail\(activeRoom, reqNote\)/);
assert.match(family, /id="privateSpaceTabs"/);
assert.match(family, /id="privateSpacePane"/);
assert.match(family, /id="privateSpaceScene"/);
assert.match(family, /src="\/static\/relationship-days\.js/);
assert.match(family, /class="relationship-plaque"/);
assert.match(family, /onclick="openRelationshipDateEditor\(\)"/);
assert.match(family, /id="relationshipDateEditor"/);
assert.match(family, /id="relationshipDateInput" type="date"/);
assert.match(family, /function openRelationshipDateEditor\(\)/);
assert.match(family, /async function saveRelationshipDate\(\)/);
assert.match(family, /\/relationship-date`/);
assert.match(family, /buildRelationshipAnniversary\(role\.config\?\.relationship_started_on,name\)/);
assert.match(family, /class="space-layer space-board"/);
assert.match(family, /class="space-cards"/);
assert.match(family, /class="space-door"/);
assert.match(family, /class="space-layer space-frame day-frame"/);
assert.match(family, /class="space-layer space-frame night-frame"/);
assert.match(family, /\/public\/private-space\/board\.webp/);
assert.match(family, /\/public\/private-space\/\$\{doorAsset\}/);
assert.match(family, /body\[data-theme="dark"\] \.day-frame/);
assert.match(family, /body\[data-theme="dark"\] \.night-frame/);
assert.match(family, /#privateSpacePane\{--paper:#f7f0e5;/);
assert.match(family, /body\[data-theme="dark"\] \.postcard-sheet\{[^}]*#121a35/);
assert.match(family, /body\[data-theme="dark"\] \.detail-text\{color:#e8ebff/);
assert.match(family, /function renderPrivateSpaceTabs\(\)/);
assert.match(family, /function openPrivateSpace\(\)/);
assert.match(family, /classList\.add\('open'\)/);
assert.match(family, /classList\.remove\('open'\)/);
assert.match(family, /function nicheSlot\(index\)/);
assert.match(family, /style="\$\{nicheSlot\(index\)\}"/);
assert.match(family, /const NICHE_PAGE_SIZE=12/);
assert.match(family, /function changeNichePage\(delta\)/);
assert.match(family, /class="niche-pager"/);
assert.match(family, /class="postcard-sheet"/);
assert.match(family, /class="postcard-menu"/);
assert.match(family, /id="postcardMentionToggle"/);
assert.match(family, /async function toggleNicheMention\(\)/);
assert.match(family, /api\('PATCH',`\/api\/idle-autonomy\/niches\/\$\{encodeURIComponent\(card\.id\)\}\?actor=/);
assert.match(family, /card\.mentioned\?'设为未提及':'设为已提及'/);
assert.match(family, /\.postcard-sheet::before\{content:none\}/);
assert.doesNotMatch(family, /OUR LITTLE SECRET/);
assert.doesNotMatch(family, /\.postcard-sheet::after\{content:'✦'/);
assert.match(family, /async function deleteNicheCard\(\)/);
assert.match(family, /api\('DELETE',`\/api\/idle-autonomy\/niches\/\$\{encodeURIComponent\(card\.id\)\}\?actor=/);
assert.match(family, /私人空间/);
assert.match(family, /\/api\/idle-autonomy\/niches\?actor=/);
assert.match(family, /class="niche-sources"/);
assert.match(family, /class="niche-state \$\{card\.mentioned\?'mentioned':'fresh'\}"/);
assert.match(family, /card\.mentioned\?'已提及':'未提及'/);
assert.doesNotMatch(family, /<details class="niche-sources"\s+open/);
assert.match(family, /confirm\(/);
assert.match(family, /\/api\/idle-autonomy\/\$\{actor\}\/config/);
assert.match(family, /class="role-test" onclick="testWake\('\$\{role\.actor\}'\)"/);
assert.match(family, /class="role-config" type="button" aria-expanded="false" aria-controls="settings_\$\{role\.actor\}" onclick="toggleRoleSettings\(this\)"/);
assert.match(family, /class="role-config-label">配置<span class="role-config-arrow" aria-hidden="true">/);
assert.match(family, /<div class="settings" id="settings_\$\{role\.actor\}" hidden>/);
assert.doesNotMatch(family, /配置与操作/);
assert.match(family, /下次随机唤醒/);
assert.match(family, /无新消息后随机间隔/);
assert.doesNotMatch(family, /<div class="packet">/);
assert.doesNotMatch(family, /状态包历史/);
assert.doesNotMatch(family, /醒来目的/);
assert.doesNotMatch(family, /打扰策略/);
assert.doesNotMatch(activity, /id="tabTimeline"/);
assert.match(homeApps, /(?:funIcon_0031_家庭动态\.png|home-icons-v4\/family-dynamics\.svg)/);
assert.match(homeApps, /url: '\/family-dynamics'/);
assert.match(home, /home-apps\.js\?v=/);

const vm = require('vm');
const renderContext = {
  escHtml: value => String(value).replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;'),
  fmtTime: () => '05:03',
};
vm.runInNewContext(family.match(/function renderTimelineEvent[\s\S]*?\n}/)[0], renderContext);
const baseEvent = {kind: 'memory_compression', title: '整理了那天的记忆'};
const withoutReflection = renderContext.renderTimelineEvent(baseEvent, 0);
assert.match(withoutReflection, /整理了那天的记忆/);
assert.doesNotMatch(withoutReflection, /event-reflection/);
const withReflection = renderContext.renderTimelineEvent({...baseEvent, reflection: '<img src=x onerror=alert(1)>'}, 0);
assert.match(withReflection, /event-reflection/);
assert.match(withReflection, /&lt;img/);
assert.doesNotMatch(withReflection, /<img/);

require('node:test').test('时间线直接展开正文，长文提供折叠，日记与书卷提供阅读跳转', () => {
  const shortThought = renderContext.renderTimelineEvent({
    kind: 'recent_thought',
    title: '岚记下了一个想法',
    detail: '想在窗台再种一盆迷迭香。',
    timestamp: 1700000000,
  }, 1);
  assert.match(shortThought, /近期想法/);
  assert.match(shortThought, /event-body/);
  assert.match(shortThought, /想在窗台再种一盆迷迭香/);
  assert.doesNotMatch(shortThought, /展开全文/);

  const longMoment = renderContext.renderTimelineEvent({
    kind: 'moment',
    title: '岚 发布了朋友圈',
    detail: '长正文段落。'.repeat(70),
    timestamp: 1700000100,
  }, 2);
  assert.match(longMoment, /event-body is-clamped/);
  assert.match(longMoment, /展开全文/);

  const diaryEvent = renderContext.renderTimelineEvent({
    kind: 'diary',
    title: '岚写了一篇日记：《雨夜茶香》',
    detail: '',
    link: { href: '/rooms?room=aion&note=note_1&return=%2Ffamily-dynamics', label: '去房间阅读' },
    timestamp: 1700000200,
  }, 3);
  assert.match(diaryEvent, /雨夜茶香/);
  assert.match(diaryEvent, /openTimelineLink\('\/rooms\?room=aion&amp;note=note_1&amp;return=%2Ffamily-dynamics'\)/);
  assert.match(diaryEvent, /去房间阅读 ↗/);

  const nebulaEvent = renderContext.renderTimelineEvent({
    kind: 'idle_event',
    title: 'Lumi翻看了《记忆星云》的《冬夜星图》',
    detail: '星图很亮。',
    link: { href: '/memory-nebula?chapter=chap_9&return=%2Ffamily-dynamics', label: '去《记忆星云》阅读' },
    timestamp: 1700000300,
  }, 4);
  assert.match(nebulaEvent, /星图很亮/);
  assert.match(nebulaEvent, /\/memory-nebula\?chapter=chap_9&amp;return=%2Ffamily-dynamics/);
  assert.match(nebulaEvent, /去《记忆星云》阅读 ↗/);
});

require('node:test').test('测试唤醒优先显示实际结果，并在结束后刷新两处', async () => {
  const cases = [
    [{ok: true, status_message: '这次选择了休息'}, '这次选择了休息'],
    [{ok: false, status_message: '这次没能选出行动'}, '这次没能选出行动'],
    [{ok: false, status_message: '心树聊完了，但摘要没存上'}, '心树聊完了，但摘要没存上'],
    [{ok: false, skipped: 'user_active'}, '刚有新消息，这次没有主动发消息'],
    [{ok: true}, '测试唤醒完成'],
  ];
  const code = family.match(/async function testWake[\s\S]*?\n}/)[0];
  for (const [result, message] of cases) {
    const calls = [];
    const context = {
      api: async (method, url) => {
        assert.equal(method, 'POST');
        assert.equal(url, '/api/idle-autonomy/aion/run-once');
        return result;
      },
      showToast: text => calls.push(text),
      loadAutonomy: async () => calls.push('设置已刷新'),
      loadTimeline: async () => calls.push('时间线已刷新'),
    };
    vm.runInNewContext(code, context);
    await context.testWake('aion');
    assert.deepEqual(calls, [message, '设置已刷新', '时间线已刷新']);
  }
});

require('node:test').test('家庭动态时间线按新→旧排列，刷新后回到顶部', async () => {
  const code = family.match(/async function loadTimeline[^\n]*/)[0];
  const items = [
    { timestamp: 300, title: '最新' },
    { timestamp: 200, title: '中间' },
    { timestamp: 100, title: '最旧' },
  ];
  const run = async options => {
    const rendered = [];
    const els = {
      timelineList: { innerHTML: '旧内容' },
      timelinePane: { scrollTop: 480 },
      timelineHours: { value: '24' },
    };
    const context = {
      $: id => els[id],
      api: async (method, url) => {
        assert.equal(method, 'GET');
        assert.equal(url, '/api/timeline?hours=24&limit=500');
        return { items };
      },
      renderTimelineEvent: item => { rendered.push(item.title); return item.title; },
      timelineRequestId: 0,
      timelineLoading: false,
      timelineItems: [],
    };
    vm.runInNewContext(code, context);
    await context.loadTimeline(options);
    return { rendered, els, context };
  };

  const first = await run();
  assert.deepEqual(first.rendered, ['最新', '中间', '最旧']);
  assert.equal(first.els.timelineList.innerHTML, '最新中间最旧');
  assert.equal(first.els.timelinePane.scrollTop, 0);
  assert.equal(first.context.timelineLoading, false);

  const quiet = await run({ quiet: true });
  assert.deepEqual(quiet.rendered, ['最新', '中间', '最旧']);
  assert.equal(quiet.els.timelineList.innerHTML, '最新中间最旧');
  assert.equal(quiet.els.timelinePane.scrollTop, 0);
});

console.log('family dynamics UI contract passed');
