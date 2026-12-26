const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

const source = fs.readFileSync(path.join(__dirname, 'static/delegation-video-preview.js'), 'utf8');

test('委托短片用原帧预览，接近视口才预加载，不开始播放或改动进度', () => {
  const handlers = {};
  let visibility;
  let draw;
  class Video {
    constructor() {
      this.readyState = 1;
      this.videoWidth = 1280;
      this.videoHeight = 720;
      this.currentTime = 0;
      this.paused = true;
      this.preload = 'metadata';
    }
    matches() { return true; }
    removeAttribute() { this.previewDone = true; }
    play() { throw new Error('预览不能调用 play()'); }
  }
  const window = {};
  vm.runInNewContext(source, {
    window, HTMLVideoElement: Video,
    IntersectionObserver: class {
      constructor(callback) { visibility = callback; }
      unobserve() {}
    },
    MutationObserver: class { observe() {} },
    document: {
      documentElement: {},
      addEventListener(type, callback) { handlers[type] = callback; },
      createElement: () => ({
        getContext: () => ({ drawImage: (...args) => { draw = args; } }),
        toDataURL: () => 'data:image/jpeg;base64,fixture',
      }),
    },
  });
  assert.equal(window.renderDelegationVideoPreview('/uploads/other.mp4', String), '');
  const html = window.renderDelegationVideoPreview('/api/delegation-media/m/t/work.mp4', String);
  assert.ok(html.includes('poster="data:image/svg+xml,'));
  assert.match(html, /controls preload="metadata" playsinline/);
  const video = new Video();
  visibility([{ target: video, isIntersecting: false }]);
  assert.equal(video.preload, 'metadata');
  visibility([{ target: video, isIntersecting: true }]);
  assert.equal(video.preload, 'auto');
  video.readyState = 2;
  handlers.loadeddata({target: video});
  assert.deepEqual(draw, [video, 0, 0, 384, 216]);
  assert.equal(video.poster, 'data:image/jpeg;base64,fixture');
  assert.equal(video.paused, true);
  assert.equal(video.currentTime, 0);
  assert.equal(video.previewDone, true);
});
