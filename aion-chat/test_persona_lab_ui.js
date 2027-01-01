const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const scriptPath = path.join(__dirname, 'static', 'persona-lab.js');
const chatHtmlPath = path.join(__dirname, 'static', 'chat.html');
const chatroomHtmlPath = path.join(__dirname, 'static', 'chatroom.html');

function loadHelpers() {
  const sandbox = { window: {}, globalThis: {} };
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;
  vm.runInNewContext(fs.readFileSync(scriptPath, 'utf8'), sandbox, { filename: 'persona-lab.js' });
  return sandbox.PersonaLabUI._helpers;
}

test('persona-lab.js 指标格式化绝不用 0 替代未知数据', () => {
  const h = loadHelpers();
  assert.equal(h.formatUnknownMetric(null), '未知');
  assert.equal(h.formatUnknownMetric(undefined, 'ms'), '未知');
  assert.equal(h.formatUnknownMetric(0, 'ms'), '0ms');
  assert.equal(h.formatUnknownMetric(320, 'ms'), '320ms');
});

test('persona-lab.js 明确区分真人发言与代聊 Agent 来源标签', () => {
  const h = loadHelpers();
  assert.equal(h.formatSourceLabel('human', '岚'), '你');
  assert.equal(h.formatSourceLabel('auto_agent', '岚'), '代聊 Agent');
  assert.equal(h.formatSourceLabel('candidate_model', 'Lumi'), 'Lumi');
});

test('persona-lab.js SSE 数据块解析稳健', () => {
  const h = loadHelpers();
  const parsed = h.parseSseBlock('data: {"type":"chunk","content":"你好"}');
  assert.equal(parsed.type, 'chunk');
  assert.equal(parsed.content, '你好');
  assert.equal(h.parseSseBlock('invalid'), null);
});

test('岚私聊与 Lumi 私聊均挂载同一套共享前端组件且不硬编码双份代码', () => {
  const chatHtml = fs.readFileSync(chatHtmlPath, 'utf8');
  const chatroomHtml = fs.readFileSync(chatroomHtmlPath, 'utf8');
  assert.match(chatHtml, /id="privateLabPane"/);
  assert.match(chatHtml, /persona-lab\.js\?v=/);
  assert.match(chatHtml, /personaId:'aion'/);

  assert.match(chatroomHtml, /id="chatroomLabPane"[^>]*data-room-surface="lumi"/);
  assert.match(chatroomHtml, /persona-lab\.js\?v=/);
  assert.match(chatroomHtml, /personaId:'connor'/);
});

test('persona-lab.js 已整合阶段二自动试聊、暂停继续停止与人工接管文案', () => {
  const src = fs.readFileSync(scriptPath, 'utf8');
  assert.match(src, /auto-chat\/start/);
  assert.match(src, /auto-chat\/pause/);
  assert.match(src, /auto-chat\/resume/);
  assert.match(src, /auto-chat\/stop/);
  assert.match(src, /已为你人工接管对话/);
});

test('persona-lab.js 分支快照标签、模型字段与岚/Lumi 菜单入口完整接入', () => {
  const h = loadHelpers();
  assert.equal(h.formatSourceLabel('branch_snapshot', '岚', 'user'), '你');
  assert.equal(h.formatSourceLabel('branch_snapshot', 'Lumi', 'assistant'), 'Lumi');
  assert.match(h.formatBranchTime(1765794600), /\d{2}-\d{2} \d{2}:\d{2}/);

  const labSrc = fs.readFileSync(scriptPath, 'utf8');
  assert.match(labSrc, /\/api\/chat-branch/);
  assert.match(labSrc, /reply-pending\/stream/);
  assert.match(labSrc, /m\.model_key/);

  const chatJs = fs.readFileSync(path.join(__dirname, 'static', 'chat.js'), 'utf8');
  const chatroomJs = fs.readFileSync(path.join(__dirname, 'static', 'chatroom.js'), 'utf8');
  assert.match(chatJs, /branchPrivateMsg\('/);
  assert.match(chatroomJs, /currentRoom\?\.type === 'connor_1v1'[\s\S]*branchChatroomMsg\('/);
});

test('persona-lab.js 提供默认关闭的系统能力开关与状态提示', () => {
  const labSrc = fs.readFileSync(scriptPath, 'utf8');
  assert.match(labSrc, /id="plabCfgCapabilities"/);
  assert.match(labSrc, /include_system_capabilities:\s*!!modalBodyEl\.querySelector\('#plabCfgCapabilities'\)\.checked/);
  assert.match(labSrc, /includeCapabilities\s*=\s*overrides\.include_system_capabilities\s*!==\s*undefined\s*\?\s*!!overrides\.include_system_capabilities\s*:\s*!!snap\.include_system_capabilities/);
  assert.match(labSrc, /snap\.include_system_capabilities\s*\?\s*'含系统能力'\s*:\s*'关闭系统能力'/);
});

test('persona-lab.js 支持历史分支测试窗、望后模式、分支时间截断记忆配置与寄信轻提示复用', () => {
  const labSrc = fs.readFileSync(scriptPath, 'utf8');
  assert.match(labSrc, /历史分支测试窗（独立隔离）/);
  assert.match(labSrc, /望后模式/);
  assert.doesNotMatch(labSrc, /回望模式/);
  assert.match(labSrc, /id="plabCfgRecallMode"/);
  assert.match(labSrc, /value="branch_cutoff"/);
  assert.match(labSrc, /id="plabCfgSceneTime"/);
  assert.match(labSrc, /id="plabCfgLiveContext"/);
  assert.match(labSrc, /aion:persona-lab-notice/);
  assert.match(labSrc, /SystemNoticeUI\.renderSystemNoticeContent/);
  assert.match(labSrc, /plab-system-notice/);

  const flJs = fs.readFileSync(path.join(__dirname, 'static', 'future-letters.js'), 'utf8');
  assert.match(flJs, /data-fl-tt-mode="lookback">望后<\/button>/);
});
