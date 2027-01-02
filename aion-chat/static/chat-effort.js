/* ── 推理档位能力统一渲染工具（私聊 / 聊天室 / 人格实验窗共用） ── */
window.AionEffortUI = (() => {
  const DEFAULT_LABELS = {
    '': '未设置（默认）',
    none: '关闭推理',
    minimal: '极低',
    low: '低',
    medium: '中',
    high: '高',
    xhigh: '更高',
    max: '最高',
  };

  function labelFor(value, cap, unsetLabel) {
    const key = String(value || '').trim().toLowerCase();
    if (!key) return unsetLabel || DEFAULT_LABELS[''];
    return (cap && cap.labels && cap.labels[key]) || DEFAULT_LABELS[key] || key;
  }

  function renderSelect(selectEl, cap, currentValue, opts = {}) {
    if (!selectEl || !cap) return { incompatible: false, state: 'unknown' };
    const allowUnset = opts.allowUnset !== false && cap.allow_unset !== false;
    const unsetLabel = opts.unsetLabel || DEFAULT_LABELS[''];
    const hintEl = opts.hintEl || null;
    const fieldEl = opts.fieldEl || null;
    const hideWhenUnsupported = !!opts.hideWhenUnsupported;
    const rawVal = (currentValue == null && opts.allowInherit) ? 'inherit' : String(currentValue || '').trim().toLowerCase();
    const explicit = rawVal && rawVal !== 'inherit';
    const state = cap.state || 'unknown';
    const list = Array.isArray(cap.configurable_efforts) ? cap.configurable_efforts : [];
    const supported = Array.isArray(cap.supported_efforts) ? cap.supported_efforts : [];

    if (state === 'unsupported') {
      selectEl.disabled = true;
      selectEl.dataset.effortIncompatible = explicit ? '1' : '0';
      if (fieldEl && hideWhenUnsupported) fieldEl.hidden = true;
      if (hintEl) {
        const note = cap.note || '当前模型不支持推理强度设置';
        hintEl.textContent = explicit ? note + '；原档位「' + rawVal + '」已保留' : note;
        hintEl.hidden = false;
        hintEl.classList.remove('is-warning');
      }
      return { incompatible: false, state };
    }

    selectEl.disabled = false;
    if (fieldEl && hideWhenUnsupported) fieldEl.hidden = false;

    const incompatible = state === 'supported' && !!explicit && !supported.includes(rawVal);
    const options = [];
    if (opts.allowInherit) options.push({ value: 'inherit', text: '沿用原有默认', incompatible: false });
    if (allowUnset) {
      options.push({ value: '', text: unsetLabel, incompatible: false });
    }
    if (incompatible) {
      options.push({
        value: rawVal,
        text: `${labelFor(rawVal, cap, unsetLabel)}（当前模型不支持）`,
        incompatible: true,
      });
    } else if (explicit && !list.includes(rawVal)) {
      options.push({
        value: rawVal,
        text: labelFor(rawVal, cap, unsetLabel),
        incompatible: false,
      });
    }
    list.forEach((lvl) => {
      options.push({
        value: lvl,
        text: labelFor(lvl, cap, unsetLabel),
        incompatible: false,
      });
    });

    selectEl.innerHTML = '';
    options.forEach((item) => {
      const opt = document.createElement('option');
      opt.value = item.value;
      opt.textContent = item.text;
      if (item.incompatible) opt.dataset.incompatible = '1';
      selectEl.appendChild(opt);
    });
    selectEl.value = rawVal || (allowUnset ? '' : (cap.default_effort || list[0] || ''));
    selectEl.dataset.effortIncompatible = incompatible ? '1' : '0';

    if (hintEl) {
      if (incompatible) {
        hintEl.textContent = `当前已存档位「${rawVal}」不被该模型支持（可用：${supported.join('、')}），已保留原配置未自动改写，请切换档位后再发送`;
        hintEl.hidden = false;
        hintEl.classList.add('is-warning');
      } else if (state === 'unknown') {
        hintEl.textContent = cap.note || '当前线路无法获取模型能力声明，手动档位是否生效以上游为准';
        hintEl.hidden = false;
        hintEl.classList.remove('is-warning');
      } else if (cap.note) {
        hintEl.textContent = cap.note;
        hintEl.hidden = false;
        hintEl.classList.remove('is-warning');
      } else {
        hintEl.textContent = '';
        hintEl.hidden = true;
        hintEl.classList.remove('is-warning');
      }
    }
    return { incompatible, state };
  }

  return { DEFAULT_LABELS, labelFor, renderSelect };
})();
