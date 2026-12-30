const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, 'static', 'settings.html'), 'utf8');
assert.match(source, /<option value="original">/);
assert.match(source, /<option value="codex_luna">GPT-5\.6 Luna/);
assert.match(source, /<option value="dtmaas_ds_flash">DeepSeek V4\.1 Flash（DTMaaS · low）/);
assert.match(source, /sentinel_route:\s*\$\("sentinelRouteInput"\)\.value/);

const functionSource = source.match(/function updateSentinelRouteUi\(\) \{[\s\S]*?\n\}/)[0];
const inputs = [{ disabled: false }, { disabled: false }, { disabled: false }];
const elements = {
  sentinelRouteInput: { value: 'codex_luna' },
  sentinelOriginalFields: {
    style: {},
    querySelectorAll: () => inputs,
  },
  sentinelRouteHint: { textContent: '' },
};
const context = { $: id => elements[id] };
vm.runInNewContext(`${functionSource}\nupdateSentinelRouteUi();`, context);

assert.equal(elements.sentinelOriginalFields.style.opacity, '0.48');
assert.ok(inputs.every(input => input.disabled));
assert.match(elements.sentinelRouteHint.textContent, /推理固定关闭/);

elements.sentinelRouteInput.value = 'dtmaas_ds_flash';
vm.runInNewContext(`${functionSource}\nupdateSentinelRouteUi();`, context);
assert.equal(elements.sentinelOriginalFields.style.opacity, '0.48');
assert.ok(inputs.every(input => input.disabled));
assert.match(elements.sentinelRouteHint.textContent, /deepseek-v4\.1-flash-1214/);

const chatroomHtml = fs.readFileSync(path.join(__dirname, 'static', 'chatroom.html'), 'utf8');
assert.match(chatroomHtml, /id="fieldStewardSentinelRoute"/);
assert.match(chatroomHtml, /id="setStewardSentinelRoute"/);
assert.match(chatroomHtml, /<option value="dtmaas_ds_flash">/);

console.log('sentinel settings UI tests passed');
