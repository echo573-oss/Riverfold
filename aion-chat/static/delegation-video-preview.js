/* 委托短片只在接近视口时解码首帧，不抢播，也不显示 WebView 自带的大占位图。 */
(function () {
  'use strict';

  const selector = 'video[data-delegation-preview]';
  const fallback = 'data:image/svg+xml,%3Csvg xmlns=%22http://www.w3.org/2000/svg%22 width=%22320%22 height=%22180%22%3E%3Crect width=%22320%22 height=%22180%22 fill=%22%2327303b%22/%3E%3C/svg%3E';

  function capture(video) {
    if (!video.matches(selector) || video.readyState < 2 || !video.videoWidth) return;
    try {
      const canvas = document.createElement('canvas');
      canvas.width = Math.min(video.videoWidth, 384);
      canvas.height = Math.max(1, Math.round(video.videoHeight * canvas.width / video.videoWidth));
      canvas.getContext('2d').drawImage(video, 0, 0, canvas.width, canvas.height);
      video.poster = canvas.toDataURL('image/jpeg', 0.8);
    } catch (_) {
      // 解码或图像读取失败时保留干净底色，不影响播放。
    }
    near?.unobserve(video);
    video.removeAttribute('data-delegation-preview');
  }

  const near = typeof IntersectionObserver === 'function' ? new IntersectionObserver(entries => {
    for (const {target, isIntersecting} of entries) {
      if (!isIntersecting) continue;
      near.unobserve(target);
      if (target.readyState >= 2) capture(target);
      else target.preload = 'auto';
    }
  }, {rootMargin: '32px'}) : null;

  function forVideos(node, fn) {
    if (node.nodeType !== 1) return;
    if (node.matches(selector)) fn(node);
    node.querySelectorAll(selector).forEach(fn);
  }

  if (near) {
    new MutationObserver(records => {
      for (const {addedNodes, removedNodes} of records) {
        for (const node of removedNodes) forVideos(node, v => { if (!v.isConnected) near.unobserve(v); });
        for (const node of addedNodes) forVideos(node, v => { if (v.isConnected) near.observe(v); });
      }
    }).observe(document.documentElement, {childList: true, subtree: true});
  }
  document.addEventListener('loadeddata', event => {
    if (event.target instanceof HTMLVideoElement) capture(event.target);
  }, true);

  window.renderDelegationVideoPreview = (url, escapeHtml) => {
    if (!url.startsWith('/api/delegation-media/')) return '';
    return `<video src="${escapeHtml(url)}" poster="${fallback}" controls preload="metadata" playsinline data-delegation-preview></video>`;
  };
})();
