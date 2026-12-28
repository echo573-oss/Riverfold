(function () {
  const KEY = 'aion_chat_theme';
  const STYLE_ID = 'aion-theme-css';
  const STYLE_HREF = '/static/theme.css?v=20261228-71c876';

  function normalizeTheme(theme) {
    return theme === 'light' ? 'light' : 'dark';
  }

  function ensureThemeStyles() {
    if (document.getElementById(STYLE_ID)) return;
    const link = document.createElement('link');
    link.id = STYLE_ID;
    link.rel = 'stylesheet';
    link.href = STYLE_HREF;
    document.head.appendChild(link);
  }

  function updateThemeChrome(theme) {
    const meta = document.querySelector('meta[name="theme-color"]');
    const isSubpage = document.documentElement?.dataset.pageTheme === 'subpage';
    const isTheater = document.body?.classList.contains('theater-page');
    const lightColor = isTheater ? '#f5e5e4' : (isSubpage ? '#fff9f5' : '#eef3ff');
    const darkColor = isSubpage ? '#1b1917' : '#050923';
    if (meta) meta.setAttribute('content', theme === 'dark' ? darkColor : lightColor);
    if (window.AionStatusBar) window.AionStatusBar.setBarStyle(theme);
  }

  function applyTheme(theme, options) {
    const next = normalizeTheme(theme);
    document.documentElement.dataset.theme = next;
    if (document.body) document.body.dataset.theme = next;
    if (!options || options.persist !== false) localStorage.setItem(KEY, next);
    updateThemeChrome(next);
    window.dispatchEvent(new CustomEvent('aion-theme-applied', { detail: { theme: next } }));
    return next;
  }

  function initialTheme() {
    return localStorage.getItem(KEY)
      || (document.body && document.body.dataset.theme)
      || document.documentElement.dataset.theme
      || 'light';
  }

  window.AionTheme = Object.assign(window.AionTheme || {}, {
    key: KEY,
    apply: applyTheme,
    ensureStyles: ensureThemeStyles,
    current: () => normalizeTheme((document.body && document.body.dataset.theme) || document.documentElement.dataset.theme || 'light')
  });
  if (!window.applyAionTheme) window.applyAionTheme = applyTheme;

  function applyCachedSkinVars() {
    if (window.AionSkin) return;
    try {
      const raw = localStorage.getItem('aion_active_skin_v1');
      if (!raw) return;
      const skin = JSON.parse(raw);
      const bg = skin && skin.backgrounds;
      if (!bg || !document.documentElement) return;
      const map = {
        '--aion-skin-home-bg-light': bg.home_light,
        '--aion-skin-home-bg-dark': bg.home_dark,
        '--aion-skin-chat-bg-light': bg.chat_light,
        '--aion-skin-chat-bg-dark': bg.chat_dark,
        '--aion-skin-chatroom-bg-light': bg.chatroom_light,
        '--aion-skin-chatroom-bg-dark': bg.chatroom_dark,
      };
      Object.entries(map).forEach(([cssVar, url]) => {
        const val = String(url || '').trim();
        if (val && !/[\r\n"'()\\]/.test(val)) {
          document.documentElement.style.setProperty(cssVar, `url("${val}")`);
        }
      });
    } catch (_) {}
  }

  function initTheme() {
    ensureThemeStyles();
    applyCachedSkinVars();
    applyTheme(initialTheme(), { persist: Boolean(localStorage.getItem(KEY)) });
  }

  if (document.body) initTheme();
  else document.addEventListener('DOMContentLoaded', initTheme, { once: true });

  window.addEventListener('storage', event => {
    if (event.key === KEY) applyTheme(event.newValue || initialTheme(), { persist: false });
  });
})();
