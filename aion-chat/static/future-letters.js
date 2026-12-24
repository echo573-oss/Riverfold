'use strict';
/* 寄往以后 · 未来信匣前端交互（与后端严格隔离契约对齐，零原生弹窗） */
(function (root) {
  const MODE_LABELS = {
    present_note: '当下随笔',
    revisit_branch: '重访旧日',
    random_memory: '随机回忆',
    free_roam: '自由漫游',
    quiet_solitude: '安静独处',
    manual: '亲手写下',
  };

  const UNLOCK_MODE_LABELS = {
    free: '自选信',
    scheduled: '定时信',
    random: '随机信',
    condition: '情境信',
  };

  const CATEGORY_EXAMPLES = {
    condition: ['拥抱信', '想念信', '成长信', '和好信', '日常信', '庆祝信'],
    scheduled: ['生日信', '节日信', '纪念日信', '四季信', '远期信', '约定信'],
    random: ['惊喜信', '彩蛋信', '恶作剧信', '漂流信'],
    free: ['悄悄话', '睡前信', '故事信', '秘密信', '未完待续'],
  };

  const CAMPAIGN_STATUS_LABELS = {
    draft: '待启动',
    running: '进行中',
    paused: '已暂停',
    completed: '已完成',
    failed: '已中止',
  };

  const OPP_STATUS_LABELS = {
    pending: '等待中',
    running: '写信中',
    completed: '已完成',
    failed: '失败',
  };

  function formatShortDate(iso) {
    if (!iso) return '';
    return String(iso).slice(0, 10);
  }

  function escapeHtml(text) {
    return String(text == null ? '' : text)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  const selectMotif = typeof module !== 'undefined' && module.exports
    ? require('./future-art/motifs.js') : root.selectMailMotif;

  function isAiRecipient(env) {
    if (!env) return false;
    const recipient = String(env.mapped_recipient_id || env.recipient_id || '').trim().toLowerCase();
    return recipient === 'aion' || recipient === 'connor';
  }

  function canForwardToChat(env) {
    return Boolean(env && isAiRecipient(env) && !env.can_open && (env.is_opened || env.is_available));
  }

  function envelopeActionLabel(env) {
    if (canForwardToChat(env)) return env.is_opened ? '点火漆再转' : '点火漆转发';
    if (env.is_opened) return '重读';
    if (env.can_open) return '拆信';
    if (env.state === 'sealed') return env.unlock_mode === 'random' ? '待到来' : '未到期';
    return '仅收信人可拆';
  }

  function renderEnvelopeCardHtml(env) {
    const motif = selectMotif(env.category_label, env.id);
    const postmark = (env.visual_style || {}).postmark || formatShortDate(env.written_at);
    const openedCls = env.is_opened ? ' is-opened' : '';
    const epigraphHtml = env.epigraph
      ? `<p class="fl-env-epigraph">${escapeHtml(env.epigraph)}</p>`
      : '';
    const actionLabel = envelopeActionLabel(env);
    const forwardable = canForwardToChat(env);
    const recipientLabel = env.recipient_name || env.recipient_id || 'TA';
    const forwardAria = `${env.is_opened ? '再转发' : '转发'}给${recipientLabel}`;
    const waxHtml = forwardable
      ? `<button type="button" class="fl-wax-badge fl-wax-forward mail-wax${env.is_opened ? ' mail-broken' : ''}" data-action="forward-to-chat" data-letter-id="${escapeHtml(env.id)}" aria-label="${escapeHtml(forwardAria)}" title="${escapeHtml('点击火漆' + forwardAria)}"></button>`
      : `<span class="fl-wax-badge mail-wax${env.is_opened ? ' mail-broken' : ''}" aria-hidden="true"></span>`;
    const btnPrimary = (!env.is_opened && env.can_open) ? ' primary' : '';
    const hint = env.is_opened ? '已拆'
      : env.unlock_mode === 'condition' ? (env.unlock_condition || '由收信人判断是否开启')
      : env.state === 'ready' ? ({ free: '随时可拆', scheduled: '已到拆封日', random: '随机来信已抵达' }[env.unlock_mode] || env.unlock_hint)
      : (env.unlock_hint || '').replace('静候到来', '等待到来');
    const integrityWarn = env.integrity_ok === false ? ' · 校验异常' : '';
    const displayCategory = (env.display_category || env.category_label || UNLOCK_MODE_LABELS[env.unlock_mode] || '').trim();
    const sourceBadge = (env.source_badge || (env.is_reunion_letter ? '重逢来信' : '')).trim();
    const mode = (UNLOCK_MODE_LABELS[env.unlock_mode] || '').slice(0, -1);
    const badge = displayCategory.includes(mode) ? displayCategory : displayCategory + ' · ' + mode;
    const metaParts = [...new Set([sourceBadge, postmark, MODE_LABELS[env.writing_mode]])]
      .filter(part => part && part !== displayCategory && part !== badge && part !== hint);

    return `
      <article class="fl-envelope mail-paper${openedCls}" data-id="${escapeHtml(env.id)}" data-motif="${motif}">
        <div class="fl-env-top">
          <span class="fl-postmark">${escapeHtml(badge)}</span>
          ${waxHtml}
        </div>
        <h3 class="fl-env-title">${escapeHtml(env.title || '无题信笺')}</h3>
        <div class="fl-env-details mail-sprig">
          ${epigraphHtml}
          <div class="fl-env-route">
            <span>${escapeHtml(env.author_name || env.author_id)}</span> →
            <span>${escapeHtml(env.recipient_name || env.recipient_id)}</span>
          </div>
          <div class="fl-env-hint mail-strip">${escapeHtml(hint || '')}${escapeHtml(integrityWarn)}</div>
        </div>
        <div class="fl-env-actions">
          <span class="fl-card-meta">${escapeHtml(metaParts.join(' · '))}</span>
          ${!forwardable && (env.is_opened || env.can_open)
            ? `<button type="button" class="fl-env-btn${btnPrimary}" data-action="open-or-read" data-letter-id="${escapeHtml(env.id)}">${actionLabel}</button>`
            : `<span class="fl-locked">${actionLabel}</span>`}
        </div>
      </article>
    `;
  }

  function canSynthesizeLetterAudio(letter) {
    if (!letter) return false;
    const author = String(letter.mapped_author_id || letter.author_id || '').trim().toLowerCase();
    return author === 'aion' || author === 'connor';
  }

  function renderAudioRow(letter, kind, state) {
    const info = letter.audio?.[kind] || {};
    const title = kind === 'body' ? '读信' : '留言';
    if (!info.ready || !info.url) {
      const loading = state?.loading;
      return `<div class="fl-audio-idle">
        <span>${title}</span>
        <button type="button" class="fl-audio-btn" data-audio-generate="${kind}"${loading ? ' disabled' : ''}>${loading ? '生成中…' : '生成语音'}</button>
      </div>`;
    }
    return `<div class="fl-audio-row">
      <button class="fl-play" type="button" aria-label="播放${title}"></button>
      <div class="fl-audio-track">
        <div class="fl-audio-info"><span>${title}</span><span class="fl-time">0:00</span></div>
        <input type="range" aria-label="${title}进度" min="0" step="0.1" value="0" disabled>
      </div>
      <button class="fl-more" type="button" aria-label="更多播放选项" aria-expanded="false">···</button>
      <audio class="fl-audio-player" aria-label="${title}" data-audio-kind="${kind}" controls preload="none" hidden src="${escapeHtml(info.url)}"></audio>
    </div>`;
  }

  function renderBodyAudioHtml(letter, state) {
    return canSynthesizeLetterAudio(letter) ? renderAudioRow(letter, 'body', state) : '';
  }

  function renderVoiceNoteCardHtml(letter, state) {
    return letter?.audio?.voice_note?.has_script ? renderAudioRow(letter, 'voice_note', state) : '';
  }

  function audioTime(seconds) {
    return Math.floor(seconds / 60) + ':' + String(Math.floor(seconds % 60)).padStart(2, '0');
  }

  function bindAudioRow(player) {
    const row = player.parentElement;
    const play = row.querySelector('.fl-play');
    const more = row.querySelector('.fl-more');
    const seek = row.querySelector('input');
    const time = row.querySelector('.fl-time');
    function sync() {
      const playing = !player.paused && !player.ended;
      play.classList.toggle('is-playing', playing);
      play.setAttribute('aria-label', (playing ? '暂停' : '播放') + player.getAttribute('aria-label'));
      const duration = player.duration;
      seek.disabled = !Number.isFinite(duration) || duration <= 0;
      if (seek.disabled) {
        time.textContent = playing ? '加载中…' : '0:00';
        return;
      }
      seek.max = duration;
      seek.value = player.currentTime;
      seek.style.setProperty('--played', player.currentTime / duration * 100 + '%');
      time.textContent = audioTime(player.currentTime) + ' / ' + audioTime(duration);
      seek.setAttribute('aria-valuetext', time.textContent);
    }
    for (const event of ['play', 'pause', 'ended', 'timeupdate', 'durationchange']) {
      player.addEventListener(event, sync);
    }
    player.addEventListener('error', () => { time.textContent = '播放失败'; });
    play.onclick = () => {
      if (!player.paused) return player.pause();
      player.play().catch(err => {
        if (err.name !== 'AbortError') time.textContent = '请重试';
      });
    };
    seek.oninput = () => {
      player.currentTime = seek.valueAsNumber;
      sync();
    };
    more.onclick = () => {
      player.hidden = !player.hidden;
      more.setAttribute('aria-expanded', String(!player.hidden));
    };
  }

  const MEDIA_PLACEHOLDER_RE = /\[\[\s*(?:图|插画|附件|图片|media|image|illustration|attachment)\s*[:：]\s*([^\[\]\r\n]+?)\s*\]\]/gi;

  function isVisualAttachment(att) {
    if (!att || typeof att !== 'object') return false;
    const mime = String(att.mime_type || '').toLowerCase();
    const kind = String(att.kind || (att.meta && att.meta.kind) || '').toLowerCase();
    return mime.startsWith('image/') || kind === 'illustration' || kind === 'image' || kind === 'history_image';
  }

  function buildAttachmentUrl(letterId, attachmentId, opts) {
    const viewer = (opts && opts.viewerId) || 'user';
    const base = `/api/future-letters/letters/${encodeURIComponent(letterId)}/attachments/${encodeURIComponent(attachmentId)}?viewer_id=${encodeURIComponent(viewer)}`;
    return (opts && opts.download) ? `${base}&download=1` : base;
  }

  function stripMediaPlaceholders(body) {
    return String(body || '')
      .replace(MEDIA_PLACEHOLDER_RE, '')
      .replace(/\n{3,}/g, '\n\n')
      .trim();
  }

  function renderIllustrationCardHtml(letterId, att, opts) {
    const url = buildAttachmentUrl(letterId, att.id, opts);
    const title = String(att.title || (att.meta && att.meta.title) || '').trim();
    const caption = String(att.caption || (att.meta && att.meta.caption) || '').trim();
    const altText = title || caption || att.filename || '随信插画';
    const inlineCls = (opts && opts.inline) ? ' is-inline' : '';
    const captionHtml = (title || caption)
      ? `<figcaption class="fl-illus-figcaption">${title ? `<span class="fl-illus-title">${escapeHtml(title)}</span>` : ''}${caption ? `<span class="fl-illus-caption">${escapeHtml(caption)}</span>` : ''}</figcaption>`
      : '';
    return `
      <figure class="fl-illus-card${inlineCls}" data-attachment-id="${escapeHtml(att.id)}">
        <button type="button" class="fl-illus-trigger" data-lightbox-att="${escapeHtml(att.id)}" aria-label="放大查看：${escapeHtml(altText)}">
          <img class="fl-illus-img" src="${escapeHtml(url)}" alt="${escapeHtml(altText)}" loading="lazy" decoding="async">
        </button>
        ${captionHtml}
      </figure>
    `;
  }

  function renderLetterContentParts(letter, opts) {
    const letterId = String((letter && letter.id) || '');
    const body = String((letter && letter.body) || '');
    const allAtts = Array.isArray(letter && letter.attachments) ? letter.attachments : [];
    const visualAtts = allAtts.filter(isVisualAttachment);
    const otherAtts = allAtts.filter((a) => !isVisualAttachment(a));

    const byKey = new Map();
    visualAtts.forEach((att) => {
      const slotKey = String(att.slot_key || (att.meta && att.meta.slot_key) || '').trim();
      if (slotKey) byKey.set(slotKey.toLowerCase(), att);
      if (att.id) byKey.set(String(att.id).toLowerCase(), att);
    });

    const usedInlineIds = new Set();
    const bodyParts = [];
    let lastIndex = 0;
    MEDIA_PLACEHOLDER_RE.lastIndex = 0;
    let match;
    while ((match = MEDIA_PLACEHOLDER_RE.exec(body)) !== null) {
      const before = body.slice(lastIndex, match.index);
      if (before) {
        bodyParts.push(`<div class="fl-body-segment">${escapeHtml(before)}</div>`);
      }
      const key = String(match[1] || '').trim().toLowerCase();
      const targetAtt = byKey.get(key);
      if (targetAtt && String(targetAtt.placement || 'inline').toLowerCase() !== 'end') {
        usedInlineIds.add(targetAtt.id);
        bodyParts.push(renderIllustrationCardHtml(letterId, targetAtt, Object.assign({}, opts, { inline: true })));
      }
      lastIndex = match.index + match[0].length;
    }
    const tail = body.slice(lastIndex);
    if (tail || !bodyParts.length) {
      bodyParts.push(`<div class="fl-body-segment">${escapeHtml(tail)}</div>`);
    }

    const endVisualAtts = visualAtts.filter((att) => !usedInlineIds.has(att.id));
    let endIllustrationsHtml = '';
    if (endVisualAtts.length) {
      const singleCls = endVisualAtts.length === 1 ? ' is-single' : '';
      endIllustrationsHtml = `
        <p class="fl-gallery-label">随信插画</p>
        <div class="fl-gallery-grid${singleCls}">
          ${endVisualAtts.map((att) => renderIllustrationCardHtml(letterId, att, Object.assign({}, opts, { inline: false }))).join('')}
        </div>
      `;
    }

    let otherAttachmentsHtml = '';
    if (otherAtts.length) {
      otherAttachmentsHtml = '<strong>附件：</strong>' + otherAtts.map((a) => (
        `<a href="${escapeHtml(buildAttachmentUrl(letterId, a.id, opts))}" target="_blank" rel="noopener">${escapeHtml(a.filename)}</a>`
      )).join(' · ');
    }

    return {
      bodyHtml: bodyParts.join(''),
      endIllustrationsHtml,
      otherAttachmentsHtml,
      visualCount: visualAtts.length,
      inlineCount: usedInlineIds.size,
      endCount: endVisualAtts.length,
    };
  }

  // 供 Node 单测直接导入验证纯渲染与文案逻辑
  const exportedHelpers = {
    formatShortDate,
    isAiRecipient,
    canForwardToChat,
    envelopeActionLabel,
    renderEnvelopeCardHtml,
    canSynthesizeLetterAudio,
    renderBodyAudioHtml,
    renderVoiceNoteCardHtml,
    isVisualAttachment,
    buildAttachmentUrl,
    stripMediaPlaceholders,
    renderIllustrationCardHtml,
    renderLetterContentParts,
    MODE_LABELS,
    UNLOCK_MODE_LABELS,
    CATEGORY_EXAMPLES,
  };
  if (typeof module !== 'undefined' && module.exports) {
    module.exports = exportedHelpers;
  }
  if (typeof window === 'undefined' || typeof document === 'undefined') {
    return;
  }
  root.FutureLettersUI = exportedHelpers;

  let metaCache = null;
  let currentFilter = 'all';
  let currentEnvelopes = [];
  let activeOpenedLetter = null;
  let pendingIdempotencyKey = '';
  const audioGenerating = { body: false, voice_note: false };

  function stopReaderAudios(exceptEl) {
    const dialog = document.getElementById('flReaderDialog');
    if (!dialog) return;
    dialog.querySelectorAll('audio.fl-audio-player').forEach((el) => {
      if (exceptEl && el === exceptEl) return;
      try {
        el.pause();
      } catch (_) {}
    });
  }

  function renderReaderAudioControls(onlyKind) {
    for (const [kind, id, render] of [
      ['body', 'flReaderBodyAudio', renderBodyAudioHtml],
      ['voice_note', 'flReaderVoiceNote', renderVoiceNoteCardHtml],
    ]) {
      if (onlyKind && onlyKind !== kind) continue;
      const box = document.getElementById(id);
      const html = render(activeOpenedLetter, { loading: audioGenerating[kind] });
      box.hidden = !html;
      box.innerHTML = html;
      const player = box.querySelector('audio');
      if (player) bindAudioRow(player);
    }
  }

  async function handleGenerateLetterAudio(kind) {
    if (!activeOpenedLetter || (kind !== 'body' && kind !== 'voice_note')) return;
    if (audioGenerating[kind]) return;
    const letter = activeOpenedLetter;
    const letterId = letter.id;
    audioGenerating[kind] = true;
    renderReaderAudioControls(kind);
    try {
      const data = await apiJson(`/api/future-letters/letters/${encodeURIComponent(letterId)}/audio`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ kind, viewer_id: 'user' }),
      });
      if (activeOpenedLetter !== letter) return;
      if (!activeOpenedLetter.audio) {
        activeOpenedLetter.audio = {
          body: { ready: false, url: null },
          voice_note: { has_script: false, ready: false, url: null },
        };
      }
      activeOpenedLetter.audio[kind] = Object.assign({}, activeOpenedLetter.audio[kind] || {}, {
        ready: true,
        url: data.url,
      });
      audioGenerating[kind] = false;
      renderReaderAudioControls(kind);
      const player = document.querySelector(`#flReaderDialog audio[data-audio-kind="${kind}"]`);
      if (player) {
        stopReaderAudios(player);
        player.play().catch(() => {});
      }
    } catch (err) {
      if (activeOpenedLetter === letter) toast(err.message || '语音生成失败');
    } finally {
      if (activeOpenedLetter === letter && audioGenerating[kind]) {
        audioGenerating[kind] = false;
        renderReaderAudioControls(kind);
      }
    }
  }

  function newIdempotencyKey() {
    if (window.crypto && typeof window.crypto.randomUUID === 'function') {
      return 'web-' + window.crypto.randomUUID();
    }
    return 'web-' + Date.now() + '-' + Math.random().toString(16).slice(2, 10);
  }

  function toast(msg) {
    if (typeof window.showToast === 'function') {
      window.showToast(msg);
    }
  }

  async function askConfirm(message, opts) {
    if (typeof window.aionConfirm === 'function') {
      return await window.aionConfirm(message, opts || {});
    }
    return true;
  }

  async function apiJson(url, opts) {
    const res = await fetch(url, Object.assign({ cache: 'no-store' }, opts || {}));
    const text = await res.text();
    let data = {};
    try {
      data = text ? JSON.parse(text) : {};
    } catch (_) {
      data = { detail: text };
    }
    if (!res.ok) {
      const detail = data && data.detail;
      const msg = (detail && typeof detail === 'object' ? detail.message : detail) || `请求失败（${res.status}）`;
      const err = new Error(msg);
      err.status = res.status;
      throw err;
    }
    return data;
  }

  function switchTab(tabName) {
    document.querySelectorAll('.fl-tab').forEach((btn) => {
      const active = btn.dataset.tab === tabName;
      btn.classList.toggle('active', active);
      btn.setAttribute('aria-selected', active ? 'true' : 'false');
    });
    document.querySelectorAll('.fl-panel').forEach((sec) => {
      sec.hidden = sec.dataset.panel !== tabName;
    });
    document.querySelector('.fl-main').scrollTop = 0;
    if (tabName === 'campaigns') {
      loadCampaigns();
    }
  }

  function updateFilterCounts() {
    for (const chip of document.querySelectorAll('.fl-chip[data-state]')) {
      const state = chip.dataset.state;
      const count = state === 'all' ? currentEnvelopes.length
        : currentEnvelopes.filter(e => e.state === state).length;
      chip.dataset.label ||= chip.textContent;
      chip.textContent = chip.dataset.label + (state === 'all' || count ? ` (${count})` : '');
    }
  }

  function renderEnvelopes() {
    const grid = document.getElementById('flEnvelopeGrid');
    if (!grid) return;
    const list = currentFilter === 'all'
      ? currentEnvelopes
      : currentEnvelopes.filter((e) => e.state === currentFilter);
    if (!list.length) {
      grid.innerHTML = '<div class="list-empty">信匣这里还是空的，可以亲手写一封信，或在「写信日」安排写信机会。</div>';
      return;
    }
    grid.innerHTML = list.map(renderEnvelopeCardHtml).join('');
  }

  async function loadLetters() {
    try {
      const data = await apiJson('/api/future-letters/letters?viewer_id=user');
      currentEnvelopes = Array.isArray(data.envelopes) ? data.envelopes : [];
      updateFilterCounts();
      renderEnvelopes();
    } catch (err) {
      toast(err.message || '加载信匣失败');
    }
  }

  function openReaderDialog(letter) {
    stopReaderAudios();
    audioGenerating.body = false;
    audioGenerating.voice_note = false;
    activeOpenedLetter = letter;
    const dialog = document.getElementById('flReaderDialog');
    const paper = document.getElementById('flReaderPaper');
    const visual = letter.visual_style || {};
    dialog.dataset.motif = selectMotif(letter.category_label, letter.id);
    paper.dataset.paper = visual.paper_style || 'plain-cotton';
    document.getElementById('flReaderPostmark').textContent =
      visual.postmark || formatShortDate(letter.written_at);
    document.getElementById('flReaderTitle').textContent = letter.title || '无题信笺';
    const epiEl = document.getElementById('flReaderEpigraph');
    epiEl.textContent = letter.epigraph || '';
    epiEl.hidden = !letter.epigraph;

    const metaBits = [
      `${letter.author_name || letter.author_id} → ${letter.recipient_name || letter.recipient_id}`,
    ];
    const readerCategory = (letter.display_category || letter.category_label || UNLOCK_MODE_LABELS[letter.unlock_mode] || '').trim();
    const readerSourceBadge = (letter.source_badge || (letter.is_reunion_letter ? '重逢来信' : '')).trim();
    if (readerSourceBadge) metaBits.push(readerSourceBadge);
    if (readerCategory && readerCategory !== readerSourceBadge) metaBits.push(readerCategory);
    if (visual.postmark && letter.written_at) metaBits.push(`写于 ${formatShortDate(letter.written_at)}`);
    document.getElementById('flReaderMeta').innerHTML = metaBits.map((b) => `<span>${escapeHtml(b)}</span>`).join('');
    const contentParts = renderLetterContentParts(letter, { viewerId: 'user' });
    const bodyEl = document.getElementById('flReaderBody');
    bodyEl.innerHTML = contentParts.bodyHtml;
    const illusBox = document.getElementById('flReaderIllustrations');
    if (illusBox) {
      illusBox.hidden = !contentParts.endIllustrationsHtml;
      illusBox.innerHTML = contentParts.endIllustrationsHtml;
    }
    bindIllustrationErrorFallbacks(dialog);
    renderReaderAudioControls();

    const attBox = document.getElementById('flReaderAttachments');
    if (contentParts.otherAttachmentsHtml) {
      attBox.hidden = false;
      attBox.innerHTML = contentParts.otherAttachmentsHtml;
    } else {
      attBox.hidden = true;
      attBox.innerHTML = '';
    }

    const traceBits = [];
    if (letter.opened_at) traceBits.push(`拆于 ${formatShortDate(letter.opened_at)}`);
    if (letter.model_key) {
      if (letter.model_verification === 'verified' && letter.confirmed_model_id) {
        traceBits.push(`模型：${letter.model_key}（已确认：${letter.confirmed_model_id}）`);
      } else if (letter.model_verification === 'unreported') {
        traceBits.push(`模型：${letter.model_key}（供应商未回传实际模型名）`);
      } else {
        traceBits.push(`模型：${letter.model_key}`);
      }
    }
    if (letter.persona_config_sha256) traceBits.push(`人设配置指纹：${letter.persona_config_sha256}`);
    if (letter.writing_mode) traceBits.push(`情境：${MODE_LABELS[letter.writing_mode] || letter.writing_mode}`);
    const ttTrace = (letter.source_trace && letter.source_trace.time_travel) || null;
    if (ttTrace && ttTrace.anchor_date) {
      traceBits.push(`重逢节点：${ttTrace.mode_label || '时空旅行'} · ${ttTrace.anchor_date}`);
    }
    document.getElementById('flReaderDetails').open = false;
    const integrity = document.getElementById('flIntegrityLabel');
    integrity.textContent = letter.integrity_ok ? '原文已校验' : '警告：原文校验未通过';
    integrity.classList.toggle('is-warning', !letter.integrity_ok);
    document.getElementById('flReaderTrace').textContent = traceBits.join('\n');

    renderReaderTimeTravelBar(letter);

    if (typeof dialog.showModal === 'function') {
      dialog.showModal();
    } else {
      dialog.setAttribute('open', 'open');
    }
    dialog.querySelector('.fl-reading-scroll').scrollTop = 0;
  }

  function extractLetterTimeTravelAnchor(letter) {
    const trace = (letter && letter.source_trace) || {};
    const src = (trace.branch && trace.branch.source_window_id && trace.branch.source_message_id)
      ? trace.branch
      : (trace.time_travel && trace.time_travel.source_window_id && trace.time_travel.source_message_id)
        ? trace.time_travel
        : (trace.random_memory && trace.random_memory.source_window_id && trace.random_memory.source_message_id)
          ? trace.random_memory
          : null;
    if (!src) return null;
    const rawPersona = String(src.persona_id || letter.mapped_author_id || letter.author_id || '').trim().toLowerCase();
    if (rawPersona !== 'aion' && rawPersona !== 'connor') return null;
    return {
      persona_id: rawPersona,
      source_window_id: String(src.source_window_id),
      source_message_id: String(src.source_message_id),
      source_window_title: String(src.source_window_title || '那段往事'),
      anchor_date: String(src.anchor_date || ''),
    };
  }

  async function launchTimeTravelFromLetter(anchor, mode, triggerBtn) {
    if (!anchor) return;
    const oldText = triggerBtn ? triggerBtn.textContent : '';
    if (triggerBtn) {
      triggerBtn.disabled = true;
      triggerBtn.textContent = '正在穿越…';
    }
    try {
      const resp = await fetch('/api/chat-branch', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          persona_id: anchor.persona_id,
          source_window_id: anchor.source_window_id,
          source_message_id: anchor.source_message_id,
          target_type: 'time_travel',
          config_overrides: { time_travel_mode: mode },
          trigger_reply: false,
        }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok || !data.window || !data.window.id) {
        throw new Error(data.detail || data.error || `创建时空旅行窗口失败 (${resp.status})`);
      }
      const targetPath = anchor.persona_id === 'connor' ? '/chatroom' : '/chat';
      const url = `${targetPath}?openLabWindow=${encodeURIComponent(data.window.id)}`;
      if (window.top && window.top !== window) {
        window.top.location.href = url;
      } else {
        window.location.href = url;
      }
    } catch (err) {
      if (typeof showToast === 'function') showToast(err.message || '无法回到该节点');
      if (triggerBtn) {
        triggerBtn.disabled = false;
        triggerBtn.textContent = oldText;
      }
    }
  }

  function renderReaderTimeTravelBar(letter) {
    const bar = document.getElementById('flReaderTimeTravelBar');
    if (!bar) return;
    const anchor = extractLetterTimeTravelAnchor(letter);
    if (!anchor) {
      bar.hidden = true;
      bar.innerHTML = '';
      return;
    }
    bar.hidden = false;
    bar.innerHTML = `
      <span class="fl-tt-label">往事节点「${escapeHtml(anchor.source_window_title)}」</span>
      <button type="button" class="fl-btn fl-btn-secondary" data-fl-tt-mode="original">回到原时空</button>
      <button type="button" class="fl-btn fl-btn-secondary" data-fl-tt-mode="lookback">回望</button>
    `;
    bar.querySelectorAll('[data-fl-tt-mode]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const mode = btn.getAttribute('data-fl-tt-mode') || 'original';
        launchTimeTravelFromLetter(anchor, mode, btn);
      });
    });
  }

  function bindIllustrationErrorFallbacks(container) {
    if (!container) return;
    container.querySelectorAll('img.fl-illus-img').forEach((img) => {
      img.addEventListener('error', () => {
        const trigger = img.closest('.fl-illus-trigger');
        if (!trigger) return;
        trigger.outerHTML = '<div class="fl-illus-fallback">这幅随信插画暂时无法显示，不影响信件正文阅读。</div>';
      }, { once: true });
    });
  }

  function openLightboxByAttachmentId(attachmentId) {
    if (!activeOpenedLetter || !attachmentId) return;
    const atts = Array.isArray(activeOpenedLetter.attachments) ? activeOpenedLetter.attachments : [];
    const att = atts.find((item) => item && item.id === attachmentId);
    if (!att) return;
    const dialog = document.getElementById('flLightboxDialog');
    const imgEl = document.getElementById('flLightboxImg');
    const titleEl = document.getElementById('flLightboxTitle');
    const captionEl = document.getElementById('flLightboxCaption');
    const dlBtn = document.getElementById('flLightboxDownloadBtn');
    if (!dialog || !imgEl) return;

    const viewUrl = buildAttachmentUrl(activeOpenedLetter.id, att.id, { viewerId: 'user' });
    const dlUrl = buildAttachmentUrl(activeOpenedLetter.id, att.id, { viewerId: 'user', download: true });
    const title = String(att.title || (att.meta && att.meta.title) || att.filename || '随信插画').trim();
    const caption = String(att.caption || (att.meta && att.meta.caption) || '').trim();

    imgEl.src = viewUrl;
    imgEl.alt = title;
    if (titleEl) titleEl.textContent = title;
    if (captionEl) {
      captionEl.textContent = caption;
      captionEl.hidden = !caption;
    }
    if (dlBtn) {
      dlBtn.href = dlUrl;
      dlBtn.setAttribute('download', att.filename || 'illustration.svg');
    }

    if (typeof dialog.showModal === 'function') {
      dialog.showModal();
    } else {
      dialog.setAttribute('open', 'open');
    }
  }

  function closeLightboxDialog() {
    const dialog = document.getElementById('flLightboxDialog');
    if (!dialog) return;
    if (typeof dialog.close === 'function' && dialog.open) {
      dialog.close();
    } else {
      dialog.removeAttribute('open');
    }
  }

  async function handleOpenOrRead(letterId) {
    const env = currentEnvelopes.find((item) => item.id === letterId);
    if (!env) return;

    try {
      if (env.is_opened) {
        const data = await apiJson(`/api/future-letters/letters/${encodeURIComponent(letterId)}/content?viewer_id=user`);
        openReaderDialog(data.letter);
        return;
      }
      if (!env.can_open) {
        toast(env.unlock_hint || '这封信还没到拆封的时候');
        return;
      }
      let confirmCondition = false;
      if (env.requires_condition_confirm) {
        const ok = await askConfirm(
          `写信人留下的开启条件是：「${env.unlock_condition || '由你自行判断'}」。确定现在拆开这封信吗？`,
          { title: '拆开情境信', confirmText: '确认拆封' }
        );
        if (!ok) return;
        confirmCondition = true;
      } else {
        const ok = await askConfirm(
          `要现在亲手拆开《${env.title || '无题信笺'}》吗？拆封时间会被记录下来。`,
          { title: '拆开信封', confirmText: '拆封阅读' }
        );
        if (!ok) return;
      }
      const data = await apiJson(`/api/future-letters/letters/${encodeURIComponent(letterId)}/open`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ viewer_id: 'user', confirm_condition: confirmCondition }),
      });
      await loadLetters();
      openReaderDialog(data.letter);
    } catch (err) {
      toast(err.message || '暂时无法拆开这封信');
    }
  }

  async function handleForwardLetter(letterId, btn) {
    const env = currentEnvelopes.find((item) => item.id === letterId);
    if (!env || !canForwardToChat(env)) return;
    const recipientName = env.recipient_name || env.recipient_id || '对方';
    const title = env.title || '无题信笺';
    let confirmCondition = false;

    if (env.is_opened) {
      const ok = await askConfirm(
        `要把《${title}》再以小卡片送到和${recipientName}的聊天窗口吗？正文仍仅${recipientName}可见。`,
        { title: `再转发给${recipientName}`, confirmText: '转发' }
      );
      if (!ok) return;
    } else if (env.requires_condition_confirm) {
      const ok = await askConfirm(
        `写信人留下的开启条件是：「${env.unlock_condition || '由收信人自行判断'}」。确定把《${title}》以小卡片送到和${recipientName}的聊天窗口吗？送达后对方就能读到，正文不会向你展示。`,
        { title: `转发情境信给${recipientName}`, confirmText: '确认转发' }
      );
      if (!ok) return;
      confirmCondition = true;
    } else {
      const ok = await askConfirm(
        `把《${title}》以小卡片送到和${recipientName}的聊天窗口吗？送达后对方就能读到，正文不会向你展示。`,
        { title: `转发给${recipientName}`, confirmText: '确认转发' }
      );
      if (!ok) return;
    }

    if (btn) {
      btn.disabled = true;
      btn.classList.add('is-forwarding');
    }
    try {
      await apiJson(`/api/future-letters/letters/${encodeURIComponent(letterId)}/forward`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ confirm_condition: confirmCondition }),
      });
      toast(`已将信封小卡片送到${recipientName}的聊天窗口`);
      await loadLetters();
    } catch (err) {
      toast(err.message || '转发失败');
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.classList.remove('is-forwarding');
      }
    }
  }

  function syncUnlockExtraFields() {
    const mode = document.getElementById('flUnlockModeSelect').value;
    document.getElementById('flUnlockExtraScheduled').hidden = mode !== 'scheduled';
    document.getElementById('flUnlockExtraRandom').hidden = mode !== 'random';
    document.getElementById('flUnlockExtraCondition').hidden = mode !== 'condition';
    const datalist = document.getElementById('flCategoryLabelOptions');
    const catInput = document.getElementById('flCategoryLabelInput');
    const examples = (metaCache && metaCache.category_label_examples && metaCache.category_label_examples[mode])
      || CATEGORY_EXAMPLES[mode]
      || [];
    if (datalist) {
      datalist.innerHTML = examples.map((item) => `<option value="${escapeHtml(item)}"></option>`).join('');
    }
    if (catInput && examples.length) {
      catInput.placeholder = `例如：${examples.slice(0, 3).join('、')}（可自由命名或留空）`;
    }
  }

  async function handleComposeSubmit(event) {
    event.preventDefault();
    const btn = document.getElementById('flSealSubmitBtn');
    const mode = document.getElementById('flUnlockModeSelect').value;
    if (!pendingIdempotencyKey) {
      pendingIdempotencyKey = newIdempotencyKey();
    }
    const payload = {
      author_id: 'user',
      recipient_id: document.getElementById('flRecipientSelect').value || 'user',
      title: document.getElementById('flTitleInput').value.trim(),
      epigraph: document.getElementById('flEpigraphInput').value.trim(),
      body: document.getElementById('flBodyInput').value.trim(),
      unlock_mode: mode,
      unlock_at: mode === 'scheduled' ? document.getElementById('flUnlockDateInput').value : null,
      unlock_window_start: mode === 'random' ? document.getElementById('flRandomStartInput').value : null,
      unlock_window_end: mode === 'random' ? document.getElementById('flRandomEndInput').value : null,
      unlock_condition: mode === 'condition' ? document.getElementById('flConditionInput').value.trim() : '',
      category_label: (document.getElementById('flCategoryLabelInput')?.value || '').trim(),
      visual_style: {
        envelope_color: document.getElementById('flColorSelect').value,
        paper_style: document.getElementById('flPaperSelect').value,
        wax_seal: document.getElementById('flWaxSelect').value,
        postmark: document.getElementById('flPostmarkInput').value.trim(),
      },
      idempotency_key: pendingIdempotencyKey,
    };
    if (!payload.title || !payload.body) {
      toast('请填写信封标题和正文');
      return;
    }

    btn.disabled = true;
    btn.textContent = '封存中…';
    try {
      await apiJson('/api/future-letters/letters', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      pendingIdempotencyKey = '';
      document.getElementById('flComposeForm').reset();
      syncUnlockExtraFields();
      toast('已用火漆封存进信匣');
      await loadLetters();
      switchTab('mailbox');
    } catch (err) {
      toast(err.message || '封存失败');
    } finally {
      btn.disabled = false;
      btn.textContent = '火漆封存进信匣';
    }
  }

  function populateMetaControls(meta) {
    metaCache = meta;
    const actors = Array.isArray(meta.actors) ? meta.actors : [];
    const models = Array.isArray(meta.models) ? meta.models : [];

    const recSelect = document.getElementById('flRecipientSelect');
    recSelect.innerHTML = actors.map((a) => (
      `<option value="${escapeHtml(a.id)}">${escapeHtml(a.display_name || a.id)}</option>`
    )).join('') + '<option value="all">未来的大家</option>';

    const aiActors = actors.filter((a) => a.can_ai_write);
    const campActor = document.getElementById('flCampActor');
    campActor.innerHTML = aiActors.map((a) => (
      `<option value="${escapeHtml(a.id)}">${escapeHtml(a.display_name || a.id)}</option>`
    )).join('');

    const campModel = document.getElementById('flCampModel');
    campModel.innerHTML = models.map((m) => (
      `<option value="${escapeHtml(m.model_key)}">${escapeHtml(m.name || m.model_key)}（${escapeHtml(m.provider)}）</option>`
    )).join('');

    const syncDefaultModel = () => {
      const selectedActor = aiActors.find((a) => a.id === campActor.value);
      if (selectedActor && selectedActor.default_model_key) {
        const exists = models.some((m) => m.model_key === selectedActor.default_model_key);
        if (exists) campModel.value = selectedActor.default_model_key;
      }
    };
    syncDefaultModel();
    campActor.onchange = syncDefaultModel;

    const modesList = document.getElementById('flCampModesList');
    const modes = Array.isArray(meta.writing_modes) ? meta.writing_modes : [];
    const defaultChecked = new Set(['revisit_branch', 'free_roam', 'quiet_solitude']);
    modesList.innerHTML = modes.map((m) => (
      `<label class="fl-mode-check">
        <input type="checkbox" name="camp_mode" value="${escapeHtml(m.id)}" ${defaultChecked.has(m.id) ? 'checked' : ''}>
        <span>${escapeHtml(m.label)}</span>
      </label>`
    )).join('');
  }

  async function loadCampaigns() {
    try {
      const data = await apiJson('/api/future-letters/campaigns');
      renderCampaigns(data.campaigns || []);
      renderStandaloneOpportunities(data.standalone_opportunities || []);
    } catch (err) {
      const box = document.getElementById('flCampaignList');
      if (box) box.innerHTML = `<div class="list-empty">${escapeHtml(err.message || '仅限本机查看写信活动')}</div>`;
    }
  }

  function renderCampaigns(list) {
    const box = document.getElementById('flCampaignList');
    if (!box) return;
    if (!list.length) {
      box.innerHTML = '<div class="list-empty">还没有创建过写信日活动。</div>';
      return;
    }
    box.innerHTML = list.map((c) => {
      const statusLabel = CAMPAIGN_STATUS_LABELS[c.status] || c.status;
      const canStart = c.status === 'draft' || c.status === 'paused';
      const canPause = c.status === 'running' || c.is_running;
      const hasFailed = (c.opportunities || []).some((o) => o.status === 'failed');
      const oppsHtml = (c.opportunities || []).map((o) => (
        `<div class="fl-opp-item">
          <span>#${o.seq} · ${escapeHtml(MODE_LABELS[o.writing_mode] || o.writing_mode)} · ${escapeHtml(OPP_STATUS_LABELS[o.status] || o.status)}</span>
          <span>${escapeHtml(o.decision_note || o.error_message || (o.letters_created_count ? `已封存 ${o.letters_created_count} 封` : ''))}</span>
        </div>`
      )).join('');
      return `
        <div class="fl-card-row">
          <div class="fl-card-head">
            <span class="fl-card-title">${escapeHtml(c.title)}（${escapeHtml(statusLabel)}）</span>
            <div class="fl-action-row">
              ${canStart ? `<button type="button" class="fl-btn-secondary" data-camp-action="start" data-camp-id="${escapeHtml(c.id)}">${c.status === 'paused' ? '继续活动' : '确认开始'}</button>` : ''}
              ${canStart && hasFailed ? `<button type="button" class="fl-btn-secondary" data-camp-action="retry" data-camp-id="${escapeHtml(c.id)}">重试失败项</button>` : ''}
              ${canPause ? `<button type="button" class="fl-btn-secondary" data-camp-action="pause" data-camp-id="${escapeHtml(c.id)}">暂停</button>` : ''}
            </div>
          </div>
          <div class="fl-card-meta">
            锁定模型：${escapeHtml(c.locked_model_key)} · 进度：${c.completed_opportunities}/${c.opportunity_count} 次机会 · 已封存：${c.letters_sealed} 封 · 模型调用：${c.used_model_calls}/${c.max_total_model_calls}
            ${c.pause_reason ? `<br>暂停说明：${escapeHtml(c.pause_reason)}` : ''}
          </div>
          <div class="fl-opp-list">${oppsHtml}</div>
        </div>
      `;
    }).join('');
  }

  function renderStandaloneOpportunities(list) {
    const box = document.getElementById('flStandaloneList');
    if (!box) return;
    if (!list.length) {
      box.innerHTML = '<div class="list-empty">暂无独立的写信机会记录。</div>';
      return;
    }
    box.innerHTML = list.map((o) => {
      const canRun = o.status === 'pending' || o.status === 'failed';
      return `
        <div class="fl-card-row">
          <div class="fl-card-head">
            <span class="fl-card-title">${escapeHtml(MODE_LABELS[o.writing_mode] || o.writing_mode)} · ${escapeHtml(OPP_STATUS_LABELS[o.status] || o.status)}</span>
            ${canRun ? `<button type="button" class="fl-btn-secondary" data-opp-run="${escapeHtml(o.id)}">立即执行此次机会</button>` : ''}
          </div>
          <div class="fl-card-meta">
            写信人：${escapeHtml(o.actor_id)} · 锁定模型：${escapeHtml(o.locked_model_key || '待指定')}
            ${o.prompt_hint ? `<br>轻提示：${escapeHtml(o.prompt_hint)}` : ''}
            ${o.decision_note ? `<br>结果：${escapeHtml(o.decision_note)}` : ''}
            ${o.error_message ? `<br>异常：${escapeHtml(o.error_message)}` : ''}
          </div>
        </div>
      `;
    }).join('');
  }

  async function createCampaignDraft(preset) {
    const actorId = document.getElementById('flCampActor').value || 'aion';
    const modelKey = document.getElementById('flCampModel').value;
    if (!modelKey) {
      toast('请先选择要锁定的模型');
      return;
    }
    const checkedModes = Array.from(document.querySelectorAll('input[name="camp_mode"]:checked')).map((el) => el.value);
    const body = {
      title: preset === 'first_trial' ? '初次体验 · 写信日' : (document.getElementById('flCampTitle').value.trim() || '写信日'),
      actor_id: actorId,
      locked_model_key: modelKey,
      preset: preset || '',
      opportunity_count: preset === 'first_trial' ? 3 : Number(document.getElementById('flCampCount').value || 3),
      allowed_modes: preset === 'first_trial' ? [] : checkedModes,
      reasoning_effort: document.getElementById('flCampEffort').value || null,
      max_exploration_rounds: Number(document.getElementById('flCampRounds').value || 8),
    };
    try {
      await apiJson('/api/future-letters/campaigns', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      toast('已创建活动草稿（尚未启动，确认后点击“确认开始”）');
      await loadCampaigns();
    } catch (err) {
      toast(err.message || '创建活动失败');
    }
  }

  async function handleCampaignAction(action, campaignId) {
    try {
      if (action === 'start' || action === 'retry') {
        const ok = await askConfirm(
          '确认启动本次写信日活动？活动会严格使用已锁定的模型，在完全独立的私密会话中运行。',
          { title: '确认启动写信日', confirmText: '启动活动' }
        );
        if (!ok) return;
        await apiJson(`/api/future-letters/campaigns/${encodeURIComponent(campaignId)}/start`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ retry_failed: action === 'retry' }),
        });
        toast('活动已启动');
      } else if (action === 'pause') {
        await apiJson(`/api/future-letters/campaigns/${encodeURIComponent(campaignId)}/pause`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ reason: '用户手动暂停' }),
        });
        toast('已请求暂停活动');
      }
      await loadCampaigns();
    } catch (err) {
      toast(err.message || '操作失败');
    }
  }

  async function handleRunStandalone(oppId, btn) {
    const ok = await askConfirm('确认使用已锁定模型执行这次独立写信机会？', { title: '执行写信机会', confirmText: '开始写信' });
    if (!ok) return;
    btn.disabled = true;
    btn.textContent = '写信中…';
    try {
      await apiJson(`/api/future-letters/opportunities/${encodeURIComponent(oppId)}/run`, {
        method: 'POST',
      });
      toast('本次写信机会已完成');
      await Promise.all([loadCampaigns(), loadLetters()]);
    } catch (err) {
      toast(err.message || '执行失败');
    } finally {
      btn.disabled = false;
      btn.textContent = '立即执行此次机会';
    }
  }

  async function handleCheckIntegrity() {
    const el = document.getElementById('flIntegrityStatus');
    el.textContent = '正在核验每一封信的完整性…';
    try {
      const data = await apiJson('/api/future-letters/integrity');
      el.textContent = data.all_ok
        ? `全部 ${data.total} 封信件原文完整性校验通过。`
        : `共 ${data.total} 封信，其中 ${data.corrupted_count} 封校验异常。`;
    } catch (err) {
      el.textContent = err.message || '校验失败';
    }
  }

  async function handleImportSubmit(event) {
    event.preventDefault();
    const fileInput = document.getElementById('flImportFile');
    const statusEl = document.getElementById('flImportStatus');
    if (!fileInput.files || !fileInput.files[0]) {
      toast('请先选择归档文件');
      return;
    }
    const form = new FormData();
    form.append('file', fileInput.files[0]);
    form.append('identity_map', document.getElementById('flIdentityMap').value.trim() || '{}');
    statusEl.textContent = '正在导入并核验完整性…';
    try {
      const res = await fetch('/api/future-letters/import', { method: 'POST', body: form });
      const data = await res.json();
      if (!res.ok) {
        const msg = (data.detail && data.detail.message) || data.detail || '导入失败';
        throw new Error(msg);
      }
      statusEl.textContent = `导入完成：新增 ${data.imported} 封，跳过重复 ${data.skipped_duplicate} 封，异常 ${data.error_count} 封。`;
      await loadLetters();
    } catch (err) {
      statusEl.textContent = err.message || '导入失败';
    }
  }

  async function init() {
    document.getElementById('flBackBtn').addEventListener('click', () => {
      if (typeof window.navigateSubPageBack === 'function') {
        window.navigateSubPageBack();
      } else {
        window.location.href = '/';
      }
    });
    document.getElementById('flRefreshBtn').addEventListener('click', () => {
      loadLetters();
      const activeTab = document.querySelector('.fl-tab.active');
      if (activeTab && activeTab.dataset.tab === 'campaigns') loadCampaigns();
    });
    document.querySelectorAll('.fl-tab').forEach((btn) => {
      btn.addEventListener('click', () => switchTab(btn.dataset.tab));
    });
    document.querySelectorAll('.fl-chip').forEach((chip) => {
      chip.addEventListener('click', () => {
        currentFilter = chip.dataset.state || 'all';
        document.querySelectorAll('.fl-chip').forEach((c) => c.classList.toggle('active', c === chip));
        renderEnvelopes();
      });
    });

    document.getElementById('flEnvelopeGrid').addEventListener('click', (e) => {
      const forwardBtn = e.target.closest('[data-action="forward-to-chat"]');
      if (forwardBtn) {
        handleForwardLetter(forwardBtn.dataset.letterId, forwardBtn);
        return;
      }
      const btn = e.target.closest('[data-action="open-or-read"]');
      if (btn) handleOpenOrRead(btn.dataset.letterId);
    });

    document.getElementById('flUnlockModeSelect').addEventListener('change', syncUnlockExtraFields);
    document.getElementById('flComposeForm').addEventListener('submit', handleComposeSubmit);

    document.getElementById('flCreateTrialBtn').addEventListener('click', () => createCampaignDraft('first_trial'));
    document.getElementById('flCampaignForm').addEventListener('submit', (e) => {
      e.preventDefault();
      createCampaignDraft('');
    });
    document.getElementById('flCampaignList').addEventListener('click', (e) => {
      const btn = e.target.closest('[data-camp-action]');
      if (btn) handleCampaignAction(btn.dataset.campAction, btn.dataset.campId);
    });
    document.getElementById('flStandaloneList').addEventListener('click', (e) => {
      const btn = e.target.closest('[data-opp-run]');
      if (btn) handleRunStandalone(btn.dataset.oppRun, btn);
    });

    document.getElementById('flExportBtn').addEventListener('click', () => {
      window.location.href = '/api/future-letters/export';
    });
    document.getElementById('flIntegrityBtn').addEventListener('click', handleCheckIntegrity);
    document.getElementById('flImportForm').addEventListener('submit', handleImportSubmit);

    const readerDialog = document.getElementById('flReaderDialog');
    readerDialog.addEventListener('click', (e) => {
      const audioBtn = e.target.closest('[data-audio-generate]');
      if (audioBtn) {
        handleGenerateLetterAudio(audioBtn.dataset.audioGenerate);
        return;
      }
      const lightboxBtn = e.target.closest('[data-lightbox-att]');
      if (lightboxBtn) {
        openLightboxByAttachmentId(lightboxBtn.dataset.lightboxAtt);
      }
    });
    const lightboxDialog = document.getElementById('flLightboxDialog');
    if (lightboxDialog) {
      lightboxDialog.addEventListener('click', (e) => {
        if (e.target === lightboxDialog) {
          closeLightboxDialog();
        }
      });
    }
    const closeLightboxBtn = document.getElementById('flCloseLightboxBtn');
    if (closeLightboxBtn) {
      closeLightboxBtn.addEventListener('click', closeLightboxDialog);
    }
    readerDialog.addEventListener('play', (e) => {
      if (e.target && e.target.matches && e.target.matches('audio.fl-audio-player')) {
        stopReaderAudios(e.target);
      }
    }, true);
    readerDialog.addEventListener('close', () => {
      activeOpenedLetter = null;
      stopReaderAudios();
    });

    document.getElementById('flCloseReaderBtn').addEventListener('click', () => {
      stopReaderAudios();
      const dialog = document.getElementById('flReaderDialog');
      if (typeof dialog.close === 'function') dialog.close();
      else dialog.removeAttribute('open');
    });
    document.getElementById('flCopyLetterBtn').addEventListener('click', async () => {
      if (!activeOpenedLetter) return;
      const cleanBody = stripMediaPlaceholders(activeOpenedLetter.body || '');
      const text = `《${activeOpenedLetter.title}》\n\n${cleanBody}`;
      try {
        await navigator.clipboard.writeText(text);
        toast('正文已复制');
      } catch (_) {
        toast('复制未成功，可手动选中正文复制');
      }
    });

    syncUnlockExtraFields();
    try {
      const meta = await apiJson('/api/future-letters/meta');
      populateMetaControls(meta);
    } catch (err) {
      toast(err.message || '初始化信匣配置失败');
    }
    await loadLetters();
    const initialTab = new URLSearchParams(window.location.search).get('tab');
    if (initialTab && ['mailbox', 'compose', 'campaigns', 'backup'].includes(initialTab)) {
      switchTab(initialTab);
    }
  }

  document.addEventListener('DOMContentLoaded', init);
})(typeof window !== 'undefined' ? window : globalThis);
