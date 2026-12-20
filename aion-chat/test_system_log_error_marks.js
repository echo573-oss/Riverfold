'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const STATIC = path.join(__dirname, 'static');
const FILTER_JS = fs.readFileSync(path.join(STATIC, 'syslog-filter.js'), 'utf8');
const CHAT_JS = fs.readFileSync(path.join(STATIC, 'chat.js'), 'utf8');
const CHATROOM_JS = fs.readFileSync(path.join(STATIC, 'chatroom.js'), 'utf8');
const CHAT_HTML = fs.readFileSync(path.join(STATIC, 'chat.html'), 'utf8');
const CHATROOM_HTML = fs.readFileSync(path.join(STATIC, 'chatroom.html'), 'utf8');

function loadFilter() {
  const store = new Map();
  const context = {
    localStorage: {
      getItem: key => (store.has(key) ? store.get(key) : null),
      setItem: (key, value) => store.set(key, String(value)),
      removeItem: key => store.delete(key),
    },
  };
  vm.createContext(context);
  vm.runInContext(FILTER_JS, context);
  return { api: context.SysLogFilter, store };
}

test('muteErrors marks error entries and leaves normal entries alone', () => {
  const { api } = loadFilter();
  const entries = [
    { log_id: 'a', has_error: true },
    { log_id: 'b', has_error: false },
    { log_id: 'c', has_error: true },
  ];
  assert.equal(api.muteErrors(entries), 2);
  assert.equal(api.isMutedError(entries[0]), true);
  assert.equal(api.isMutedError(entries[1]), false);
  assert.equal(api.isMutedError(entries[2]), true);
});

test('muteErrors is idempotent and reports only newly muted entries', () => {
  const { api } = loadFilter();
  const entries = [{ log_id: 'a', has_error: true }];
  assert.equal(api.muteErrors(entries), 1);
  assert.equal(api.muteErrors(entries), 0);
});

test('muted state survives a reload and can be cleared', () => {
  const { api, store } = loadFilter();
  api.muteErrors([{ log_id: 'a', has_error: true }]);
  assert.equal(store.size, 1);

  const reloaded = loadFilter();
  reloaded.api.muteErrors([{ log_id: 'a', has_error: true }]);
  assert.equal(reloaded.api.isMutedError({ log_id: 'a', has_error: true }), true);

  assert.equal(api.unmuteAllErrors(), 1);
  assert.equal(api.isMutedError({ log_id: 'a', has_error: true }), false);
});

test('entries without a stable key are never muted', () => {
  const { api } = loadFilter();
  assert.equal(api.muteErrors([{ has_error: true }]), 0);
  assert.equal(api.isMutedError({ has_error: true }), false);
});

test('private chat renders muted errors without the red error style', () => {
  assert.match(
    CHAT_JS,
    /const isError = d\.has_error && !\(api && typeof api\.isMutedError === 'function' && api\.isMutedError\(d\)\);/
  );
});

test('chatroom renders muted errors without the red error style', () => {
  assert.match(
    CHATROOM_JS,
    /const isError = !!d\.has_error && !\(api && typeof api\.isMutedError === 'function' && api\.isMutedError\(d\)\);/
  );
  // 环境语音条目同样不再标红
  assert.match(CHATROOM_JS, /d\.has_error && !muted \? 'cr-syslog-entry error-entry' : 'cr-syslog-entry'/);
});

test('both system log panels expose the clear-error-marks button and omit the clear-all button', () => {
  assert.match(CHAT_HTML, /id="sysLogClearMarksBtn"[^>]*onclick="clearSystemLogErrorMarks\(\)"/);
  assert.match(CHATROOM_HTML, /id="crSysLogClearMarksBtn"[^>]*onclick="crClearSystemLogErrorMarks\(\)"/);
  assert.equal(/onclick="clearSystemLog\(\)"/.test(CHAT_HTML), false);
  assert.equal(/onclick="crClearSystemLog\(\)"/.test(CHATROOM_HTML), false);
  assert.match(CHAT_JS, /function clearSystemLogErrorMarks\(\)/);
  assert.match(CHATROOM_JS, /function crClearSystemLogErrorMarks\(\)/);
});

test('the clear button keeps the log entries instead of deleting them', () => {
  const clearMarks = CHAT_JS.slice(
    CHAT_JS.indexOf('function clearSystemLogErrorMarks()'),
    CHAT_JS.indexOf('function clearSystemLogErrorMarks()') + 700
  );
  assert.match(clearMarks, /muteErrors\(systemLogs\)/);
  assert.equal(/api\('DELETE'/.test(clearMarks), false);
  assert.equal(/systemLogs\s*=\s*\[\]/.test(clearMarks), false);
});
