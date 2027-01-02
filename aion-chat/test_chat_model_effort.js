const assert = require('node:assert/strict');
const fs = require('node:fs');
const test = require('node:test');
const vm = require('node:vm');
const { chromium } = require(process.env.PLAYWRIGHT_PATH || 'playwright');

test('Android 打包的公共脚本可以解析', () => {
  const asset = __dirname + '/../AionApp/app/src/main/assets/static/common.js';
  assert.doesNotThrow(() => new vm.Script(fs.readFileSync(asset, 'utf8'), {filename: asset}));
});

test('聊天选模时显示 302 五档，切回 SIWC 不覆盖原强度', async () => {
  const browser = await chromium.launch({channel: 'chrome', headless: true});
  try {
    for (const width of [390, 1280]) {
      const page = await browser.newPage({viewport: {width, height: 800}});
      const read = f => fs.readFileSync(__dirname + '/static/' + f, 'utf8');
      const slice = (f, from, to) => read(f).split(from)[1].split(to)[0];
      await page.route('**/*', route => route.fulfill({contentType:'text/html', body:
        '<select id="modelSelect"' + slice('chat.html','<select id="modelSelect"', '<label id="codexVerbosityLabel"') +
        '<div id="fieldAionModel"><select id="setAionModel"' + slice('chatroom.html','<select id="setAionModel"', '<div class="field" id="fieldCodexVerbosity">')}));
      await page.goto('http://effort.test/');
      await page.addScriptTag({content: `
        const $ = id => document.getElementById(id);
        let currentConvId = null;
        const conversations = [{id:'one',reasoning_effort:'medium'},{id:'two',reasoning_effort:'low'}];
        const models = [{key:'A',provider:'siwc'}, {key:'B',provider:'302.ai',ai302_effort:'high',fable_cache:'5m'}];
        const chatroomModels = models;
        const api = async (...args) => { window.saved = args; return {config:{},room:{}}; };
        for (const id of ['modelSelect','setAionModel','setConnorModel'])
          for (const m of models) $(id).add(new Option(m.key, m.key));
        localStorage.setItem('aion_siwc_reasoning_effort','low');
        function renderModelEffort()${slice('chat.js','function renderModelEffort()', 'async function syncCodexVerbosity')}
        async function changeModel()${slice('chat.js','async function changeModel()', 'async function toggleIncludeGroupMessages')}
        function crModelEffort(${slice('chatroom.js','function crModelEffort(', 'function crPopulateSettings')}
      `});
      await page.selectOption('#modelSelect','B');
      assert.equal(await page.inputValue('#siwcEffortSelect'),'high');
      await page.selectOption('#siwcEffortSelect','max');
      assert.deepEqual(await page.evaluate(() => window.saved), ['PUT','/api/settings',{ai302_effort:'max'}]);
      assert.equal(await page.inputValue('#fableCache'), '5m');
      await page.selectOption('#fableCache','mixed');
      assert.deepEqual(await page.evaluate(() => window.saved), ['PUT','/api/settings',{fable_cache:'mixed'}]);
      await page.selectOption('#modelSelect','A');
      assert.ok(await page.isHidden('#fableCache'));
      assert.equal(await page.inputValue('#siwcEffortSelect'),'low');
      await page.evaluate(() => { currentConvId='one';renderModelEffort(); });
      await page.selectOption('#siwcEffortSelect','high');
      assert.deepEqual(await page.evaluate(() => window.saved), ['PUT','/api/settings/siwc_reasoning_effort',
        {scope:'private',window_id:'one',native:false,reasoning_effort:'high'}]);
      await page.evaluate(() => { currentConvId='two'; renderModelEffort(); });
      assert.equal(await page.inputValue('#siwcEffortSelect'),'low');
      await page.evaluate(() => { currentConvId='one';renderModelEffort(); });
      assert.equal(await page.inputValue('#siwcEffortSelect'),'high');
      await page.selectOption('#setConnorModel','B');
      assert.equal(await page.inputValue('#setAi302Effort'),'max');
      assert.equal(await page.inputValue('#setFableCache'),'mixed');
      assert.ok(await page.isVisible('#setReasoningEffort'));
      await page.selectOption('#setAionModel','B');
      assert.ok(await page.isHidden('#setReasoningEffort'));
      await page.setContent(read('chatroom.html').slice(read('chatroom.html').indexOf('<div class="settings-overlay"')).split('<script')[0]);
      await page.addScriptTag({content: `
        let currentRoom, rooms=[], chatroomModel='A', chatroomConnorModel='A',
            crTtsEnabled=false, crTtsAionVoice='', crTtsConnorVoice='', chatroomReplyOrder='random',
            crAiName='甲', crConnorName='乙', roomTitleEl=document.createElement('span');
        const noop=()=>{}, applyChatroomNames=noop, crApplyAmbientVoiceConfig=noop,
              crCurrentSettingsConfig=()=>({}), renderModelOptions=()=>'<option value="A">A</option>',
              updateHeaderActions=noop, crAmbientReadInputs=()=>({}), crSendTTSState=noop,
              crAmbientSyncRunning=async()=>{}, renderRoomList=noop, closeSettings=noop,
              crSaveSettingsSnapshot=noop, toast=s=>window.notice=s;
        window.fetch = async (url, opts) => {
          if(url.endsWith('/siwc_reasoning_effort')) window.roomSaved = JSON.parse(opts.body);
          return {ok:true};
        };
        function crPopulateSettings${slice('chatroom.js','function crPopulateSettings', 'async function openSettings')}
        async function saveSettings${slice('chatroom.js','async function saveSettings', 'async function triggerDigest')}
      `});
      await page.evaluate(async () => {
        currentRoom={id:'first',type:'group'};
        crPopulateSettings(currentRoom,{reasoning_effort:'low'});
        $('setReasoningEffort').value='high';
        await saveSettings();
        currentRoom={id:'second',type:'connor_1v1'};
        crPopulateSettings(currentRoom,{reasoning_effort:'medium'});
      });
      assert.equal(await page.evaluate(() => window.notice),'已保存');
      assert.deepEqual(await page.evaluate(() => window.roomSaved),
        {scope:'room',window_id:'first',native:false,reasoning_effort:'high'});
      assert.equal(await page.inputValue('#setReasoningEffort'),'medium');
      await page.close();
    }
  } finally { await browser.close(); }
});
